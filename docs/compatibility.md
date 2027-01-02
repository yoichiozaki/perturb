# Compatibility, migration and distribution

## Parallel and resumed searches

The `parallel` and `resume` run settings do not change the exploration schema.
Only verified v3 explorations can be resumed.
The resume settings and registrations must match the earlier search, and its
candidate budget may be increased. Parallel harnesses require a fresh
environment object for each arm. C# retains its existing exploration signatures
and adds overloads for these settings; Python and TypeScript add optional
settings to their existing APIs.

## Search halt and work (2.0.0)

`perturb.dev/v3` searches record an explicit `work` after `budget` and
require `halt` after `complete` at a cut, including a control left undecided
by an abort. Only a stop that interrupts the count also writes `stoppedAt`.
`changes.json` sides include the optional `work` and `halt`. Older readers
reject these fields. Uncut searches with no work limit, `v1` explorations and
`v2` semantic searches keep their bytes.

`--work` is optional (1 to 1,000,000). The host applies it per case. C# adds
overloads of `Runner.ExploreAsync` and `Harness.ExploreAsync`, preserving
the earlier signatures for compiled callers. A resume inherits the verified
limit unless supplied; a replacement must cover every proposal already
examined, not just the candidates. After a work cut or interrupted drain,
the boundary counts only the examined prefix. Do not infer completeness
from `eligible == attempted` ([ADR 0086](adr/0086-search-halt-and-work-budget.md)).

TypeScript now includes `calls` in the identity of a `late` fault, as Python
and C# already did ([ADR 0090](adr/0090-reference-rules-search.md)). Rerun
old TypeScript searches if different `calls` values can be placed at the
same write. Their candidates or omission counts may differ even at a cut,
so the old record may no longer verify. No API or file shape changed.

## Version policy

The `perturb-agents` wheel and the `Perturb`, `Perturb.Cli` and `Perturb.Extensions.AI` NuGet packages share one version and follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). From 1.0.0:

- A **patch** release fixes defects. It never changes the verdict of a valid experiment, the order in which faults are selected, how invocations are counted, or which outcome wins when several apply. Rejecting malformed input that was wrongly accepted counts as a fix.
- A **minor** release adds features, such as a fault kind, a check kind or an adapter. Existing definitions and records keep their meaning.
- A **major** release is required to remove or change a public API listed in [`conformance/api.json`](../conformance/api.json) or to change the meaning of a valid definition. It ships with migration notes.

`conformance/fitness.py` compares the exported API of both SDKs and all adapters with the snapshot on every build, so an unintended change fails CI. The snapshot covers declarations, not every runtime behavior; the conformance vectors and the [compatibility corpus](#compatibility-corpus) cover behavior.

Python adds `perturb.adapters.sync.scenario` for manually written synchronous
scenarios and `perturb.adapters.sync.send` for a synchronous `attach` send ([ADR 0076](adr/0076-synchronous-python-agents.md)). Existing APIs,
definitions and records are unchanged: `attach` still calls an unwrapped `send`
on the event loop and awaits its result. A `send` that returns
anything but an awaitable, whose awaited result is itself an awaitable or a
generator, or that raises `HarnessError`, now ends the arm as
Infrastructure Error; it was recorded as the agent's failure, or as an answer,
which could pass with `answers=False`. The plain-tool and HTTP adapters support synchronous
tools and clients.

Each runtime states the same release: the version of the newest released heading of [`CHANGELOG.md`](../CHANGELOG.md), which Python writes in the form of PEP 440 (`2.0.0rc1` for `2.0.0-rc.1`). Completing a milestone raises the SDK constants and package files of all three together with a new heading, and `conformance/fitness.py` fails when one differs ([ADR 0049](adr/0049-release-hygiene.md)). `perturb.version` in a record's manifest is that version.

The TypeScript `perturb-agents/tools` subpath adds tool definition instrumentation without changing record or definition formats. Async generator definitions and async iterable results are refused; synchronous definitions are wrapped with an accurately mapped promise return type. Of the tools that the OpenAI Agents SDK built, a local shell and an `apply_patch` tool are wired; instrument the options of a function tool before construction. Unsupported definitions are refused with what to do instead ([ADR 0077](adr/0077-typescript-tools.md#amendment-tools-that-an-sdk-built-89)).

The TypeScript `perturb-agents/scripted` subpath adds `ScriptedModel`, an offline model for the OpenAI SDKs. It changes no record or definition format, and the Python and C# models keep their behaviour, which the shared vectors in [`conformance/scripted-model.json`](../conformance/scripted-model.json) now pin ([ADR 0084](adr/0084-typescript-scripted-model.md)).

The TypeScript attach harness (`attach` from `perturb-agents`, `wireModel` from `/fetch`, `wireTools` from `/tools` and `runHost` from `/host`) only adds names. It writes the definitions, records and summaries of the Python and C# harnesses, so a finding that one language wrote reproduces under the same harness in another ([ADR 0087](adr/0087-typescript-attach-harness.md)). `instrumentTools` now gives an instrumented function the name of the original, which a framework may read, and makes it as enumerable as the original, so a spread of the definition keeps it. With `wireModel` and `wireTools`, the tool calls of one answer that start together record `gather`, and a search offers `defer` on them ([ADR 0067](adr/0067-parallel-tool-calls.md#amendment-the-typescript-harness-89)). A tool that runs outside the arm, such as an unregistered local shell or the function of a definition that `wireTools` was given, ends it as Infrastructure Error ([ADR 0087](adr/0087-typescript-attach-harness.md#amendment-a-function-that-the-harness-did-not-wire-89)). The TypeScript `perturb init` takes `--agent` and then writes a toy agent and its host; without it, it does what it did ([ADR 0057](adr/0057-host-command-line.md#amendment-the-typescript-scaffold-89)).

The `TypeError` that the TypeScript `cut` (`perturb-agents/fetch`) and `response_loss` (`/mcp` and `/a2a`) give a client is now `fetch`'s own: its message is `terminated` in the middle of a body and `fetch failed` before the answer, and its `cause` has the code `UND_ERR_SOCKET`. Perturb's words moved to the message of the `cause`, so code that matched them in the error itself must read it there. No definition, record or public name changes. A client that retries by the message or the code, such as LangChain and the Vercel AI SDK, now sends the request again, so its arm records another call where it used to end its run; the OpenAI, MCP and A2A SDKs behave as before.

## Contract versions

Distilled scripts are optional in `v3` definitions, with separate required
`control` and `treatment` turn lists. A provider-error turn is
`{"error":"provider"}`; it contains no provider message. Older readers reject
`script` and the `diverged` issue; upgrade all writers and readers before
sharing a distilled definition or its records. Existing definitions and
records without a script keep their meaning. The TypeScript engine replays
scripts through `RecordedModel` from `perturb-agents/scripted`, as Python and
C# do through their recorded models. `[]` represents a
text response regardless of finality; adapters synthesize text from turn
position rather than retaining the original reply, and the host controls
whether another request follows.

The wire format has its own version, separate from the package version:

Campaign plans and results are opt-in `perturb.dev/campaign/v1alpha1` and
`perturb.dev/campaign-result/v1alpha1` documents
([ADR 0078](adr/0078-predeclared-campaigns.md)). They do not change existing
definitions, run records, pooling or seed-based comparisons. A historical
record can be used in a campaign only when its v3 host manifest contains the
declared campaign and cell identities; missing work is not inferred or dropped.
The output-folder claim accepts `campaign` and refuses to mix `campaign.json`
with other commands' evidence. Other writers likewise refuse a campaign folder.
Python's `reporting.Output` and TypeScript's `Output` gain the `campaign` value.

| Contract | Packages that write it | Readers |
|---|---|---|
| `perturb.dev/v1alpha1` | 0.1.0 | 0.1.0, 1.x and 2.x |
| `perturb.dev/v1` | 1.x and 2.x | 1.x and 2.x |
| `perturb.dev/v2` | 1.19.0 and 1.20.0, the `semantic` commands and functions | From 1.19.0; `replay` and `verify-search` from 2.0.0 |
| `perturb.dev/v3alpha1` | 1.19.0 and 1.20.0, the preview of `v3` | 1.19.0 and 1.20.0 |
| `perturb.dev/v3` | From 2.0.0-rc.1 | From 2.0.0-rc.1 |

Every 2.x release runs `v1alpha1`, `v1` and `v3` definitions and reads the evidence of all but the preview ([ADR 0092](adr/0092-the-v3-freeze.md)). [Migrating from 1.x to 2.0](#migrating-from-1x-to-20) says what to do with each. The notes below name the release that made each change; those of 1.19.0 and 1.20.0 describe `v3` under its preview name, `v3alpha1`.

Nothing writes [v2](../spec/contract.md#semantic-evidence-v2) since 2.0.0-rc.1. `replay` verifies a run of it and `verify-search` a search; statistics, comparison and pooling do not take these files. To judge an answer by its evidence, name a [semantic profile](guide/facts.md#semantic-evidence) in a `v3` definition and run it with a fresh control. Do not relabel old metrics or records.

The v2 search reader measures embedded run budgets on compact ASCII JSON in all three runtimes ([ADR 0044](adr/0044-semantic-search-run-budget.md)). Before 1.19.0, C# could refuse a valid search solely because whitespace inside a run exceeded its raw 4 MiB limit. The outer raw-byte limit and standalone run limits did not change, nor did a record field or public API.

Readers use case-sensitive keys and reject unknown fields. A new required field, a changed default or a changed event meaning needs a new contract version and migration fixtures. [ADR 0005](adr/0005-contract-v1.md) records what v1 added: a per-arm deadline, a provenance manifest, custom fault kinds and comparison statistics.

1.1 adds one optional field to v1 records, `verdict`, which writers always emit and readers verify when present ([ADR 0007](adr/0007-verdict-field.md)). Readers from 1.1 on accept v1 records with or without it. A 1.0.0 reader rejects a record that has it; 1.0.0 was never published to a package registry, so this affects only builds made from this repository's first commit.

1.2 adds no field to records or definitions. It adds derived outputs ([ADR 0008](adr/0008-pooled-and-paired-statistics.md)): a new file, `pool.json`, and a `paired` object in `comparison.json`. A consumer that rejects unknown fields in `comparison.json` must accept `paired`. In C#, `Comparison` gained `Paired` as an init-only property, so its positional constructor is unchanged; a `Comparison` built with it has no paired analysis.

1.2 also bounds an arm's metrics at 256, so that every record a run can produce stays within the readers' 96 MiB limit. A scenario that returns more now ends its arm as Infrastructure Error, and readers reject a row with more; no earlier release wrote such a row from the built-in hosts, and with long traces such a record could already exceed the limit. Python records are written without indentation, as .NET records always were; a consumer that compares record bytes rather than JSON values will see the difference.

1.3 adds exploration ([ADR 0009](adr/0009-fault-exploration.md), [ADR 0010](adr/0010-exploring-agents-that-vary.md)) without changing records or definitions: a candidate is an ordinary `perturb.dev/v1` definition whose faults name an exact `agent` and `invocation`, so every 1.x reader, report and gate accepts a finding. `explore.json` is a new derived file, described by [explore.schema.json](../spec/explore.schema.json) and versioned by its `apiVersion`. The public API gains Python `explore`, `Exploration`, `Candidate`, `Treatments`, `VariedCall` and `perturb.reporting.report_exploration`, and C# `Runner.ExploreAsync`, `Exploration`, `Candidate`, `Treatments`, `VariedCall` and `Reports.WriteExploration`; nothing existing changed signature.

1.4 adds a built-in fault kind, `defer`, to `perturb.dev/v1` ([ADR 0011](adr/0011-concurrent-calls.md)). A 1.3 reader rejects a definition or record that uses it, as it rejects any unknown kind, and `perturb.dev/v1alpha1` cannot express it. A host that registered a custom kind named `defer` must rename it, because custom kinds cannot override built-in ones. Records keep their shape: a deferral is an `inject` event, and readers accept a commit after a call that `defer` let other calls pass; a record without `defer` is checked exactly as before. The public API gains Python `Session.gather` and C# `Trial.GatherAsync`; nothing existing changed signature. The HTTP adapters gain the custom kind `cut`, enabled like the other HTTP kinds. Exploration places `defer` on calls inside a gather and `cut` on requests through the HTTP adapters without the definition naming them ([ADR 0012](adr/0012-exploring-cuts-and-orders.md)), so the same definition explored with 1.4 can run more candidates and report more findings than with 1.3; `explore.json` keeps its shape.

1.5 adds the HTTP adapters' custom kinds `truncate`, `malformed_arguments` and `content_filter`, enabled like `cut` ([ADR 0013](adr/0013-model-response-faults.md)). Definitions, records and `explore.json` keep their shape, and nothing in the public API changed signature. Exploration offers all three on Chat Completions and Responses requests, so a definition explored through the HTTP adapters with 1.5 can run more candidates and report more findings than with 1.4. `conformance/explore-cut.json` is now `conformance/explore-model.json`.

1.6 adds the HTTP adapters' custom kind `prompt_filter`, enabled like the others ([ADR 0014](adr/0014-content-filters-through-frameworks.md)), and exploration offers it on Chat Completions and Responses requests, so an exploration through the HTTP adapters can run more candidates than with 1.5. The fixed variants of the reference hosts now hand off on an empty reply, and every reference host takes `--explore`. Python's `exit_code` also accepts an `Exploration`. Definitions and records are unchanged.

1.7 adds Python's `perturb.adapters.mcp.operations` and C#'s `Perturb.Adapters.McpTools.Operations`, which derive operations from MCP tool annotations ([ADR 0015](adr/0015-tools-over-mcp.md)). Nothing else changes. The reference refund hosts, which are not shipped, now pin `mcp` 2.3.0 with `tenacity` 9.1.4 and `ModelContextProtocol.Core` 2.4.1 for `--tools mcp`.

1.8 adds Python's `perturb.adapters.mcp.WireTransport` and C#'s `Perturb.Adapters.McpWireHandler`, which fail the tool calls of an MCP client on its Streamable HTTP traffic, and their custom kind `session_lost`, enabled with `perturb.adapters.mcp.INTERVENTIONS` or `McpWireHandler.Faults` ([ADR 0016](adr/0016-faults-on-mcp-traffic.md)). Exploration offers `session_lost` on every tool call through them, so an exploration of an agent on the wire runs more candidates than one that wraps its tools. Definitions, records and `explore.json` keep their shape, and nothing existing changed signature. The reference .NET refund host, which is not shipped, now also pins `ModelContextProtocol.AspNetCore` 2.4.1 and `Microsoft.AspNetCore.TestHost` 10.0.16 and references the ASP.NET Core shared framework for `--transport http`.

1.9 adds Python's `perturb.adapters.a2a.WireTransport` and C#'s `Perturb.Adapters.A2AWireHandler`, which fail the messages of an Agent2Agent client to named remote agents on its HTTP traffic, and their custom kind `task_failed`, enabled with `perturb.adapters.a2a.INTERVENTIONS` or `A2AWireHandler.Faults` ([ADR 0017](adr/0017-faults-on-a2a-traffic.md)). Exploration offers `task_failed` on every message through them. Definitions, records and `explore.json` keep their shape, and nothing existing changed signature. The scripted models of the reference Agent Framework hosts, which are not shipped, now also read a tool result that contains `failed` as a failure, and the hosts pin `a2a-sdk` 1.4.1, `agent-framework-a2a` 1.0.0b261215 and `httpx` 0.29.0 in Python, and `Microsoft.Agents.AI.A2A` 1.29.0-rc1 and `A2A.AspNetCore` 1.0.0-preview4 in .NET.

### Metric relations (1.19.0)

`agrees` and `changed` are opt-in v1 check kinds. They add an optional last `reference` field to Python `Check` and an init-only `Reference` property to C# `Check` without changing its positional constructor. Upgrade both writers and readers before using these checks. Older readers reject unfamiliar check kinds; exporting them to v1alpha1 is an error. No existing record, design or default is reinterpreted. For a comparison rerun both variants with the same new design; old aggregate metrics cannot reconstruct missing observations.

### Evidence corrections after 1.9 (1.19.0)

No experiment definition, run outcome, event, public signature or record shape changes. Readers accept records where a built-in `fail`, `timeout` or `replace` prevented later eligible rules on that call from firing. They still enforce the required prefix. A custom handler's return cannot be reconstructed; see [known limitations](known-limitations.md).

Regenerate derived explorations rather than editing them. With passing controls but no candidates, `complete` can be true but the verdict changes from `passed` to `incomplete` (exit 3). The exploration schema rejects an empty pass. If a signal escaped before all candidate rules fired, that treatment now counts as missed, not failed for the combination. This can remove a finding and expose candidates previously pruned. The underlying failed arm remains `unhandled`. CI must check the verdict, not just `complete` or the absence of findings.

### Commit binding (1.19.0)

No definition, event, outcome, signature or record shape changes. Readers now accept a valid record in which a younger held call of an operation and agent committed, or in which the current call did not commit and a held call did; earlier readers refused it. They bind a commit to the call whose `response_loss` selection matches the following event. A record accepted before is judged identically: the binding chosen for every commit is the same. Two calls with the same operation, agent and selection remain indistinguishable in v1; [`perturb.dev/v3alpha1`](#attempt-evidence-1190) records the attempt.

### Attempt evidence (1.19.0)

`perturb.dev/v3alpha1` is opt-in: a `v1` definition, record, event or verdict does not change, and `v1` records are written byte for byte as before. A definition that states `v3alpha1` has the same fields and one more check kind, `committed`; its records add `call` to `inject` and `commit` events and `stop` to `inject` events ([contract](../spec/contract.md#attempt-evidence)). One execution rule differs: a `response_loss` rule's `limit` is consumed at commit, so deferred writes that all selected a `limit: 1` rule lose one reply instead of one each. Earlier readers reject `v3alpha1` definitions and records as unknown versions. To migrate a definition, change its `apiVersion` and run it again; never relabel a record. Pools and comparisons refuse to mix the two versions.

Public API changes, all additive except one: Python `Experiment` gains a last field `api_version` (default `perturb.dev/v1`), `Event` gains `call` and `stop` with defaults and a `document()` method, `Session` gains `attempt`, and `perturb.model` gains `V3`. C# `Experiment` gains `V3` and `ApiVersion`, `Experiment.Create` an overload with a last optional `apiVersion` parameter (the 1.x signature remains, so compiled callers keep binding to it), `TraceEvent` init-only `Call` and `Stop`, `Check` init-only `Operation` (Python `Check.operation`) for the `committed` check, and `Trial` gains `Attempt`. `Receipt` gains `Receipt.unknown(value)` in Python, whose `committed` field is now typed `bool | None`, and `Receipt<T>.Unknown(value)` with the init-only `IsUnknown` in C#; a type checker may ask code that reads `committed` to handle `None`.

The built-in registries gain the targets `inflight` and `inflight-retry` (the same agents, which send each refund request once more after an injected failure). `Experiment.Definition(redact, version)` now takes `string? version = null`, meaning the definition's own version: source compatible, but a compiled caller that relied on the old default passes `perturb.dev/v1` explicitly, which a `v3alpha1` definition refuses. Python `Experiment.definition(version=None)` changed the same way. Exploration (`explore`, `Runner.ExploreAsync`) accepts `v3alpha1` definitions: `explore.json` then states `perturb.dev/v3alpha1`, so `spec/explore.schema.json` now admits that `apiVersion` and requires the evidence rows to follow it.

### Exposure (1.19.0)

`v1` definitions, records and verdicts do not change, and `v1` records are written byte for byte as before. A `v3alpha1` record now has `exposure` on every `inject` event, and readers refuse a `v3alpha1` record without it, so `v3alpha1` records written before this change no longer read: run the definition again ([ADR 0022](adr/0022-exposure.md)). A `v3alpha1` treatment whose rule fired but never applied is now Not Exercised with `unexposed-N` (exit 3) where it was Passed. That changed 48 of the 134 [fault pairs](../conformance/fault-pairs.json), every one with `defer` alone on its call or a custom kind that continues with nothing to report, the `custom-continue-then-fail` attempt vector, and any `v3alpha1` run of `malformed_arguments` on an answer without tool calls, of a rewrite on an HTTP error, of one of two response effects on one request, or of a custom kind whose adapter does not report. A third-party adapter whose handler returns continue must call `session.expose(attempt, rule, applied)` / `trial.Expose(attempt, rule, applied)` for its treatments to pass in `v3alpha1`. The issue pattern of `spec/run.schema.json` and `spec/explore.schema.json` admits `unexposed-N`. The readers' pre-decode allowance grew from seven to eight values per event.

Public API changes, all additive: Python `Event` gains `exposure` (default `None`), `FaultContext` a last field `attempt` (default 0) and `Session` the method `expose(attempt, rule, applied)`; C# `TraceEvent` gains init-only `Exposure`, `FaultContext` init-only `Attempt` and `Trial` the method `Expose(int, int, bool)`.

A `v3alpha1` `explore.json` now gives each candidate `exposures`, which `spec/explore.schema.json` requires there and forbids in `v1`; a `v3alpha1` `explore.json` written before this change no longer validates, so explore again. `v1` explorations are unchanged byte for byte. Public API changes, all additive: Python `Exposure` and the last `Candidate` field `exposures` (default empty); C# `Exposure` and the init-only `Candidate.Exposures` (default empty).

### Phases (1.19.0)

`v1` definitions are not checked and run as before. A `v3alpha1` definition whose rules could put two effects in one later phase of one call, such as `cut` and `truncate` on one model request or MCP `session_lost` before `replace` on one read, is now refused before any arm runs ([ADR 0023](adr/0023-phases.md)); aim the rules at different invocations, agents or call windows. Records are unchanged, and none of the 134 fault pairs changed. The adapters' handlers now carry their phases (`cut`, `truncate`, `content_filter`, `malformed_arguments` and `swap_subject` in `response`, MCP `session_lost` in `dispatch`); a host that wraps them drops the phases and is not refused. The Agent Framework hosts in `integrations/agents` now exit 2, before any arm runs, on a definition they cannot load or their registration refuses; they ended with an unhandled error before.

Public API changes, all additive: Python `Phase`, `phased(phase, handler)`, `phase_of(handler)` and the keyword `phases` of `Experiment.validate`; C# `FaultPhase` and `FaultPhases.Phased(FaultPhase, FaultHandler)` / `FaultPhases.Of(FaultHandler)`.

### Adapter port (1.19.0)

Definitions, records and verdicts do not change. The shipped adapters now drive the session or trial through a public `Port` ([ADR 0024](adr/0024-port.md)) instead of private members, and `Perturb.Extensions.AI` no longer sees the core's internals. An adapter that called Python `Session._dispatch` or `Session._fail` should use `Port(session).read`, `call` or `write` with `offers`, and `Port(session).defect(error)`; the private members remain but are not supported. C# adapters cannot reach the internal overloads, `Trial.Fail` or `Trial.Interrupted` outside the core; use `new Port(trial)` and `Port.Interrupted`.

Public API changes, all additive: Python `Port` with `operations`, `read`, `call`, `write`, `defect`, `expose` and `note`; C# `Port` with `Operations`, `CallAsync`, `ReadAsync`, `WriteAsync`, `Defect`, `Expose`, `Note` and the static `Interrupted`.

### Search boundary (1.19.0)

`v1` explorations are unchanged byte for byte, and `spec/explore.schema.json` forbids the new fields there. A `v3alpha1` `explore.json` now has `boundary`, after `varied`, and each candidate `exposed`, after `exposures` ([ADR 0025](adr/0025-search-boundary.md)); the schema requires both, so a `v3alpha1` `explore.json` written before this change no longer validates: explore again. The search itself is unchanged: the same definitions propose the same candidates in the same order. A new top-level command, `perturb verify-search <explore.json>`, verifies a `v3alpha1` exploration by replaying it (`perturb semantic verify-search` is unchanged).

Public API changes, all additive: Python `Boundary`, `SearchedCall`, the last `Candidate` field `exposed` (default 0), the last `Exploration` field `boundary` (default `None`) and `perturb.reporting.read_exploration(path)`; C# `Boundary`, `SearchedCall`, init-only `Candidate.Exposed` and `Exploration.Boundary`, `Exploration.Parse(ReadOnlySpan<byte>)` and `Exploration.ByteLimit`.

### Call facts in search evidence (1.19.0)

`v1` definitions, records and explorations do not change, and the schemas forbid `gather` there. A `v3alpha1` record now states `"gather": true` on every `call` event made inside a gather with another member, after `rule` ([ADR 0025](adr/0025-search-boundary.md#amendment-call-facts-are-evidence-42)); readers refuse `gather` on any other event or with any other value. `v3alpha1` records written before this change still read, but a record of an agent that gathers calls is no longer what the runtime writes for it, so run the definition again before comparing records. A `v3alpha1` `explore.json` now holds every row of the definition's run in `boundary.baseline` and the later trials of each extended candidate in the new, required `boundary.extended`; a `v3alpha1` `explore.json` written before this change no longer validates or verifies: explore again. The search is unchanged: the same definitions propose the same candidates in the same order.

The C# readers now refuse `null` in place of an absent `call`, `stop`, `exposure` or `gather`, as the Python readers always did; no writer produced one. Public API changes, additive apart from `Boundary`, which has not been released: Python `Extension` and `Event.gather` (default `False`), and `Boundary.extended` after `baseline`; C# `Extension`, init-only `TraceEvent.Gather` and `Boundary.Extended` after `Baseline`.

### Facts and obligations (1.19.0)

`v1` definitions, records and explorations do not change; the schemas and both parsers refuse `facts`, `count` and `permits` outside `v3alpha1`. A `v3alpha1` definition without `facts` writes the same records as before. One that declares facts writes `facts` and `decisions` in every row, after `events` ([ADR 0026](adr/0026-facts-and-obligations.md)); readers refuse them in a row of any other design. A simulator can report facts unconditionally: a run of a definition without declarations ignores them. The `v2` semantic profiles and their records are unchanged.

Public API changes, all additive: Python `Declaration`, `Session.observe(fact)`, `Experiment.facts`, the `Check` fields `role`, `min`, `max`, `per`, `grant`, `consume`, `revoke`, `scope` and `closed`, `Trial.facts` and `Trial.decisions` (after `error`), `Observation.facts` and the keyword `facts` of `evaluate`; C# `Declaration`, `Trial.Observe(Fact)`, `Experiment.Facts`, the init-only `Check` properties `Role`, `Min`, `Max`, `Per`, `Grant`, `Consume`, `Revoke`, `Scope` and `Closed`, `Result.Facts` and `Result.Decisions`, and init-only `Observation.Facts`. `Fact` and `Decision` are the types of semantic evidence; a fact's `anchor` must be 0 when reported.

### Sampling and tolerance (1.19.0)

`v1` definitions and records do not change; the schemas and both parsers refuse `sampling`, `tolerance` and `confidence` outside `v3alpha1`. A `v3alpha1` definition without `sampling` writes the same records as before. One that declares independent sampling writes `assurance` after `verdict`, and its verdict, exit code and `passed` are the assurance's ([ADR 0027](adr/0027-sampling-and-tolerance.md)): a run that passed every arm is `incomplete` (exit 3) when it has too few treatments for its tolerance or declares none. Readers refuse `assurance` in a record of any other design. Exploration refuses a definition that declares independent sampling. `pool --bound` is refused for a definition that declares sampling, and a `--bound` pool whose records' seeds agree modulo 10,000 is now `incomplete` (`repeated_seed`) where it could pass before. `compare` and `pool --before` change only for declared definitions.

Public API changes: Python `Experiment.sampling`, `tolerance` and `confidence` (after `facts`), `Session.seed` and `Run.assurance`; C# `Experiment.Sampling`, `Tolerance` and `Confidence`, `Trial.Seed` and `Run.Assurance`. `Assurance` from 1.12 has not been released: C# `Assurance.Bound`, `Confidence` and `Required` are now `int?`, and `Assurance.Evaluate` takes `int?` bound, confidence and distinct and a last optional `repeated`, the inputs of Python's rule.

### Semantic profiles (1.19.0)

`v1` definitions and records do not change; the schemas and both parsers refuse `profile` and `attested` checks outside `v3alpha1`. `v2` plans, records, searches and the `semantic` commands do not change, and their readers decide each case with the same evaluator as before. That evaluator now also refuses a treatment whose first call of the profile's operation is not followed by the case's injection, which no runtime writes, for `proposal.v1` too ([ADR 0028](adr/0028-semantic-profiles.md)). A `v3alpha1` definition that names a profile writes `facts` and `decisions` in every row, and a decision's `reason` is then the profile's label; `run.schema.json` keeps the closed list of reasons for every other design. Pools and comparisons refuse to mix a `v2` record with a `v3alpha1` one, as before.

Public API changes, all additive: Python `ProfileCase`, `Experiment.profile` (the last field), the keyword `control` of `evaluate`, and `Tape(session)` without `validate`, a tape that reports to the arm's row; C# `ProfileCase`, `Experiment.Profile` and the public constructor `Tape(Trial)`. A `v3alpha1` definition of `proposal.v1` parses only with `swap_subject` registered, like any custom kind.

### Reference interpreter (1.19.0)

No definition, record shape, verdict or public API changes. Both `v3alpha1` readers now refuse a `defer` recorded as `applied` whose call commits, or records an unknown effect, with only notes and its own injections recorded since: nothing happened while it held its call, so it changed nothing (`R-ATTEMPT-2`, [ADR 0029](adr/0029-reference-interpreter.md)). A mark or any event of another call, an unknown effect included, makes a deferral applied, as before. No runtime writes the refused record, so only an edited record is affected. `v1` readers do not change.

### Outages and virtual time (1.19.0)

`v1` definitions and records do not change; the schemas and both parsers refuse `domains`, `outage` rules and an event `time` outside `v3alpha1` ([ADR 0030](adr/0030-outages-and-virtual-time.md)). A `v3alpha1` definition without `domains` writes the same records as before, and its `delay` still waits in real time. One with `domains` records `time` on every event and `outage` and `release` events in its treatments, and its delays and waits take no real time, so a host that measured wall time across a `delay` sees none. `replay` appends ` at T` to every event of such a record; other records print as before. The HTML report labels transitions and shows the time. The readers' pre-decode allowance grew from eight to nine values per event. The experiment schema requires `operation` only for kinds other than `outage`.

Public API changes, all additive: Python `Clock`, `Domain`, `Session.clock`, `Experiment.domains` (the last field) and `Experiment.timed`, the `Fault` fields `domain` and `until` (after `value`), and `Event.time` (after `gather`); C# `VirtualClock`, `Domain`, `Trial.Clock`, `Experiment.Domains`, `Experiment.Timed`, `Experiment.ClockLimit`, init-only `Fault.Domain` and `Fault.Until` (the constructor is unchanged), and `TraceEvent.Time`.

### A2A tasks that fail after the work (1.19.0)

No definition, record or `explore.json` shape changes. `perturb.adapters.a2a.INTERVENTIONS` and `A2AWireHandler.Faults` gain a second custom kind, `task_failed_after_commit`, declared in the `response` phase ([ADR 0031](adr/0031-protocol-lifecycles.md)). A host that merges these mappings with its own kind of that name keeps whichever it merges last. The adapters offer the new kind on every message, so a search on a host that registers these interventions now also tries it at every delegated call: one more candidate per message site, two on the reference A2A hosts, and possibly more findings. Under `v3alpha1`, a definition whose rules could put the new kind and another `response` effect, such as an HTTP rewrite, on one call is refused when it is bound, as for any custom kind of that phase. `task_failed` does not change.

Requests are read more strictly, in both SDKs. A `SendMessage` or `SendStreamingMessage` request to a named agent that both SDKs could not write back in an answer now ends the arm as Infrastructure Error, even with no fault: one with a lone surrogate in any string or property name, an integer of more than 4300 digits, or a number beyond the largest double. Before, it passed when no fault acted, and `task_failed`, which echoes the message, raised in .NET for a lone surrogate and in Python for a non-streaming message. The Python adapter now reads a request's bytes as the .NET one does: a body with a byte-order mark, in UTF-16 or UTF-32, or with NaN or Infinity passes unobserved, as it already did in .NET, where Python used to observe it. In .NET, a request whose method is not Unicode text now passes unobserved, as in Python, where it used to throw. In both SDKs, a request nested more than 64 arrays and objects deep now passes unobserved: .NET used to read requests up to 1024 deep and Python up to its recursion limit, and `task_failed` threw in .NET on a message nested more than 64 deep while Python answered with the failed task.

### A2A task methods after a failed task (1.19.0)

No definition, record, `explore.json` shape or public API changes. After `task_failed` or `task_failed_after_commit` answered that a named agent failed a task, the protocol 1.0 requests `GetTask`, `CancelTask` and `SubscribeToTask` about that task, to the same agent, no longer reach it: the adapter answers them as the A2A Python SDK's server answers about a failed task, and records nothing ([ADR 0033](adr/0033-task-methods-agree.md)). Before, the agent answered: with the completed task after `task_failed_after_commit`, and with `TaskNotFound` (-32001) after `task_failed`. A host that confirmed a commit through those answers now reads the failure, and must read its business state instead. In Python, a request whose `method` is not a string, such as a list, used to raise `TypeError`; it now passes unobserved, as it does in .NET.

Both SDKs now read a property that repeats in a request alike. Its last value counts, in the place of its first. In .NET, `task_failed` threw `ArgumentException` when the message repeated a property, and an id that repeated one was written back with every repetition. The values that a repeated property hides still count toward the 64-deep limit and the writing, as .NET's reader always counted them: in Python, a message request that hides a value nested too deep now passes unobserved, and one that hides a value that no answer could write now ends the arm as Infrastructure Error. Before, both were observed. An agent's answer that hides a value nested more than 64 deep is no longer a result in Python, as in .NET.

### MCP requests read alike (1.19.0)

No definition, record, `explore.json` shape or public API changes. The MCP wire adapters read a request as the A2A ones do ([ADR 0034](adr/0034-mcp-requests-read-alike.md)):

- **Depth.** A tool call nested more than 64 arrays and objects deep now passes unobserved in both SDKs, so no fault acts on it. This narrows the 1.9 decision that raised .NET's `MaxDepth` to 1,024. Before, .NET observed calls up to 1,024 deep, and Python up to its recursion limit, past which `RecursionError` escaped the transport.
- **Unwritable calls.** A tool call that both SDKs could not write back now ends the arm as Infrastructure Error, even with no fault. That is one with a lone surrogate in any string or property name, an integer of more than 4300 digits, or a number beyond the largest double, counting the values that a repeated property hides. Before, such a call to a registered tool was observed, except that Python could not read an integer of more than 4300 digits and passed the call unobserved. A tool name with a lone surrogate threw out of `SendAsync` in .NET, and named an unregistered tool in Python.
- **Bytes.** The Python adapter reads a request's bytes as the .NET one does. A body with a byte-order mark, in UTF-16 or UTF-32, or with NaN or Infinity now passes unobserved in Python too, where it used to be observed.
- **Methods.** In .NET, a request whose method is not Unicode text now passes unobserved, as in Python, where it used to throw.
- **Property names.** A property whose name is not Unicode text is now no property that either SDK looks for, in the MCP and A2A requests and in an A2A agent's answer. In .NET, such a name used to throw `InvalidOperationException` out of the handler, wherever `TryGetProperty` met it on its way to another name; Python read it as any other. A request with such a name now passes unobserved when it is not a tool call or message, and fails closed as one that no answer could write back when it is.
- **Repeated properties.** A property that repeats counts with its last value, in the place of its first:
  - `replace` writes an id that repeats a property back that way in .NET, which used to write every repetition.
  - A .NET fixture gets the arguments that way, as a Python one always did. Before, it saw every repetition.

  The A2A handler now gives its fixture the message the same way.
- **`session_lost`.** It builds its 404 before it records the injection as applied.

### A2A agents named alike (1.19.0)

No definition, record, `explore.json` shape or public API changes. The A2A wire adapters compute an agent's endpoint by the steps that the MCP adapters use for a session ([ADR 0036](adr/0036-a2a-agents-named-alike.md)). Before, each SDK compared the URLs that its library gave it, so they disagreed on some.

- In Python, a message or task request to an agent's URL written another way now reaches the agent, as it did in .NET: an escaped unreserved character such as `%72`, escaped dot segments, `127.1` or `0x7f.0.0.1` for `127.0.0.1`, and IPv6 written in another form.
- In .NET, a request to a URL with an escaped `[` now reaches an agent whose URL has `[`, and a request to an internationalized name reaches an agent written in Punycode, as in Python.
- An agent's URL whose host is not written in ASCII, such as an internationalized name in Unicode, or is an IPv6 address with a zone, is now refused, as a URL that is not absolute http or https is. Write the name in Punycode. A request whose host has a zone passes unobserved in both SDKs; before, .NET dropped the zone.
- In Python, a port out of range in an agent's URL is refused with the same message as in .NET.
- An agent's URL that holds a space or a control character, such as a trailing space from a configuration value, is now refused in both SDKs. Before, .NET trimmed a trailing space and Python kept it as `%20`, so the agent was observed only in .NET.

### An MCP session lost stays lost (1.19.0)

No definition, record, `explore.json` shape or public API changes. After `session_lost` is recorded applied on a request that names one session (exactly one `Mcp-Session-Id` field whose value, without the spaces and tabs around it, is visible ASCII), the MCP wire adapters answer every later request with that id to the same endpoint 404, whatever its method, without reading or sending it ([ADR 0035](adr/0035-mcp-session-lost-stays-lost.md)). Before, they passed those requests to the server, which still had the session.

- A tool call in the lost session is no longer an invocation. It records no event, takes no rule and leaves the rule's count untouched, so a rule for a later call now meets the first call of the next session. A client that retried in place used to reach the server, run a write again and record a second `call` and `commit`; it now reads 404.
- A request in the lost session that would fail closed, such as a batch or a call to an unregistered tool, now gets 404 instead of ending the arm as Infrastructure Error.
- The client's closing DELETE of the lost session gets 404 instead of reaching the server. Agent Framework Python logs it as a warning; the reference hosts' records do not change.
- A loss that a later rule masked, a lost call without a session header, and a header that names no session (two fields, or a value that is empty or not visible ASCII) change nothing after it, as before. Neither does a URL whose host is an IPv6 address with a zone.
- The endpoint of a session is computed alike in both SDKs: the path normalized as RFC 3986 section 6.2.2 says, a numeric host as the IPv4 address that .NET's `Uri` reads, and a host name in its ASCII form. In .NET, an `Mcp-Session-Id` among the content's headers counts, as `HttpClient` sends it.

### Streamed proposal swap (1.19.0)

No definition, record, `explore.json` shape or public API changes. A model request under `ProposalSwap` may now stream. Before, a request with `"stream": true` ended the arm as Infrastructure Error. Now `swap_subject` acts on the streamed Chat Completions or Responses answer, and the records equal those of the same run without streaming ([ADR 0032](adr/0032-streamed-proposal-swap.md)). A `stream` member that is neither `true` nor `false`, such as `null`, is still refused. A streamed answer that the SDKs would assemble differently ends the arm as Infrastructure Error instead of being rewritten: several choices, tool calls whose indexes do not come in order, a call that states its name twice, or Responses events whose statements of a call's arguments disagree.

The proposal fixture is read more strictly, in both SDKs, and the JSON path changes too. These now end the arm as Infrastructure Error:

- a request or answer nested more than 64 arrays and objects deep;
- one with NaN or Infinity, an integer of more than 4300 digits, or a number beyond the largest double;
- a lone surrogate in any string or member name;
- a byte-order mark.

Before this change, Python read a JSON answer nested 65 to about 990 levels deep that .NET refused. An answer with a number beyond the largest double, such as `1e400`, went the other way: .NET passed it through, and Python failed. The other HTTP kinds do not change.

### Search comparison (1.19.0)

No definition, record or `explore.json` shape changes. `compare-search` is a new command that writes two new files, `changes.json` ([schema](../spec/changes.schema.json)) and `changes.xml` ([ADR 0039](adr/0039-search-comparison.md)). Public API changes are additive: Python `perturb.reporting` gains `compare_searches`, `report_search_comparison` and `search_lines` and the `SearchSide`, `SearchChange` and `SearchComparison` dictionaries; C# gains the records `SearchSide`, `SearchChange` and `SearchComparison` and `Reports.WriteSearchComparison`; TypeScript gains `compareSearches`, `reportSearchComparison`, `searchLines` and their types. One behavior changes: writing a run, a pool or an exploration into a folder now also removes a `changes.json` and `changes.xml` there, as it already removed `comparison.json` and `pool.json`, so a reused output folder never mixes a comparison with other evidence.

### Stop file (1.19.0)

`--stop-file ""` is now a usage error (exit 2) in the three command lines. Python and TypeScript used to stop such a run before its first operation, because an empty path read as the current folder. The .NET command line now stops when the path is an existing folder, as the other two already did ([#46](https://github.com/yoichiozaki/perturb/issues/46)). A script that passes a variable that may be empty must now pass the option only when the variable is set.

### A request that ends in an exception (1.19.0)

The attach harness now requires, by default, that every arm's request gets an answer ([#49](https://github.com/yoichiozaki/perturb/issues/49)). An attached agent whose request handler raises its own exception, for example `raise AgentCrashed() from error` after a fault or a framework that gives up on a failed model call, used to pass unless an invariant or goal broke; now each such arm fails "The request gets an answer", and `explore` reports it as a finding with the exception's type. Definitions the harness writes therefore end with one more check, `require` of the mark `answered`, which the harness records when `send` returns, and `finding-N.json` files written before this change do not have it. A reproduction of such a file still runs, but it does not judge the answer. Pass `answers=False` (`Answers = false`) for a handler that may raise by design, which restores the old behavior exactly. The harness's own mark does not appear among a finding's observed steps. A search whose control fails now explains why in its summary, with the control's broken rules, last steps and exception message; written files never hold the message. Public API changes are additive: `attach(..., answers=True)` and `HarnessOptions.Answers`, and `Exploration.baseline` in Python and TypeScript and `Exploration.Baseline` in C#, the rows of the definition's run kept in memory.

### Placements that changed nothing (1.19.0)

A `perturb.dev/v3alpha1` search now labels a candidate whose every treatment changed nothing `ineffective` rather than `incomplete` ([ADR 0040](adr/0040-ineffective-placements.md), [#50](https://github.com/yoichiozaki/perturb/issues/50)): every control passed, and each treatment is Not Exercised only because of `unexposed-N` rules whose injections were all `ineffective`. Such a candidate no longer makes the search incomplete, so searches whose deferrals had no other call to overtake, such as `experiments/stock/hold.json` with the fixed agent, now exit 0 instead of 3, and `compare-search` no longer gives them as a reason. A search passes only when at least one candidate passed. `v1` explorations do not change: a `v1` record states no exposure, and the schema forbids `ineffective` there.

A `v3alpha1` `explore.json` now has `boundary.ineffective`, after `incomplete`, and `attempted` is the sum of the four verdict counts. One written before this change, with such a candidate labelled `incomplete` and no `ineffective` count, no longer validates or verifies: explore again. The search is otherwise unchanged: the same definitions propose the same candidates in the same order, and an `ineffective` candidate is not extended, as an incomplete one was not. `changes.json` may state the status `ineffective` for an earlier finding that is now unresolved, and the reason `every later candidate changed nothing`. The CLIs' boundary line adds `N placement(s) changed nothing`, and `explore.html` labels such candidates "Changed nothing".

Public API changes: the candidate verdict may be `ineffective` (Python `CandidateVerdict`, a `Literal` that `Candidate.verdict` now uses; TypeScript `CandidateVerdict`; C# `Candidate.Verdict` stays a string). `Boundary` gains `ineffective` (`Ineffective`) after `incomplete`, a positional parameter in all three runtimes, so code that constructs a `Boundary` positionally must add it; `Boundary` has not been released.

### What the earlier search could not see (1.19.0)

This change sorted each later finding into four kinds and reported the calls the later search stopped covering ([#53](https://github.com/yoichiozaki/perturb/issues/53), [ADR 0039](adr/0039-search-comparison.md)); the later moved-findings change adds a fifth kind. For the same two explorations, four outcomes changed:

- A later finding whose fault set contains baseline findings, so that the baseline never ran it, was `new` and exited 1. It is now `masked`, with `by` naming those findings, and exits 0, or 3 when it breaks a check none of them broke. `experiments/compare/canary.json` broken to fixed exits 0 with 4 masked and 2 fixed.
- A later finding the baseline could not have covered was `new` and exited 1: more faults than the baseline's `depth`, a kind the baseline did not register, a baseline cut by its budget or a stop, or an unfinished baseline candidate inside the set. It is now `unsearched` and exits 3: explore the baseline again with the same depth, budget and kinds.
- A later finding whose fault set violated before but that breaks a check it did not break then was `persisting` and exited 0. It is now `new` and exits 1.
- A call the baseline placed faults on that the later search made in only some trials, after the same faults, is `lost` and exits 3.

`changes.json` requires `masked`, `unsearched` and `lost`, each side states its `depth` and `budget`, and a masked change has `by`; a `changes.json` written before this change no longer validates. The summary line counts masked, unsearched and lost findings, and `changes.xml` reports a masked finding as skipped and an unsearched finding or a lost call as an error. `explore.json` does not change.

Public API changes, none released: C# `SearchSide` gains `Depth` and `Budget` after `Variant`, and `SearchComparison` gains `Masked` and `Unsearched` after `Persisting` and `Lost` after `Unresolved`, all positional; `SearchChange` gains an optional last `By`, and the record `LostCall` is new. Python's `SearchSide` and `SearchComparison` dictionaries gain the same keys, with the new `MaskedChange` and `LostCall`, and TypeScript's interfaces gain them too and export `LostCall`. The built-in registry gains the target `canary`.

### Domains in canonical order (1.19.0)

The canonical definition lists `domains` in the ordinal order of their names, whatever order a definition gives them ([#56](https://github.com/yoichiozaki/perturb/issues/56)). A `perturb.dev/v3alpha1` record or `explore.json` of a definition whose domains were not in that order now lists them sorted, and `Experiment.domains` (`Domains` in C#) holds them in that order. Every reader already accepted either order, so records written before this change still verify. `compare` and `pool` in Python and TypeScript, and `compare-search` in TypeScript, now accept two records whose definitions differ only in the order of their domains, as C# did; another member list or another order of the faults is still refused. The public API does not change.

### Records no runtime writes (1.19.0)

The readers refuse more `perturb.dev/v3alpha1` records that no runtime writes ([#61](https://github.com/yoichiozaki/perturb/issues/61)). Runs, definitions that run, and the records the SDKs write do not change, and `v1` records read as before. What changes:

- **Deferrals.** A deferral recorded `applied` needs a mark or another call's event after its call's last injection, even when the row ends there, and a call's deferrals record one exposure.
- **Time.** In a timed record, a `response_loss` has its commit's time, and a delay past 86,400,000 ms ends its arm as Aborted.
- **Profiles.** A profile row refuses an `unknown` event of an operation that is not a write.
- **Definitions.** A `committed` check makes its operation a write, so a definition with a `replace` rule on that operation is refused when parsed. The refusal for `replace` with `response_loss` on one operation now reads `Operation 'x' cannot be both a read (replace) and a write (response_loss or committed)` in all three SDKs; it read `cannot use both replace (read) and response_loss (write)`.
- **Proposals.** The `proposal.v1` evaluator binds the proposal's facts to the events, not to fixed anchors. A run with a note before the first `model` call now passes the `exposure` check, where it decided `unlinked`. A record that an earlier runtime wrote with that `unlinked` decision is refused, because its decisions differ from the ones the reader computes: run it again. A record whose wire facts are not anchored at the first `model` call (or its swap), or whose dispatch is anchored at or after the `post` call that committed, now decides `unlinked` or `order` and is refused if it recorded `ok`.

The public API does not change.

### Search record bounds (1.19.0)

A `perturb.dev/v3alpha1` search bounds the records it writes ([ADR 0048](adr/0048-search-record-bounds.md), [#62](https://github.com/yoichiozaki/perturb/issues/62)). What changes:

- **Layout.** A `v3alpha1` `explore.json` is written without whitespace; its JSON values are unchanged, so only a consumer that compares bytes sees it. A `v1` `explore.json` stays indented. `finding-N.json` stays indented unless that would take it past the 65,536 bytes `run` reads; then it is written without whitespace. A finding that does not fit even then is refused before any file is written, where a search used to write a finding that `run` refused. The attached harness writes its findings by the same rule.
- **Size stop.** The boundary's `omitted` gains `size`, the fault sets left when the next candidate would have taken `explore.json` past 96 MiB; `eligible` adds it. A `v3alpha1` `explore.json` written before this change has no `omitted.size` and is refused: explore the definition again. `Boundary` gains `size` (`Size` in C#, `size` in TypeScript), last and 0 by default; a compiled C# caller of its constructor is rebuilt.
- **Readers.** Every reader refuses a candidate whose passed and failed treatments exceed its exposed ones, whose exposed and missed treatments exceed its trials, whose issues name a check or rule it lacks or come in another order than its first trial shows them, or, with one trial, whose counts differ from its evidence's. C# checks each count before adding any, so a forged `int.MaxValue` no longer wraps. `varied` may hold up to (1 + extended candidates) × `trials` × `max_calls` entries, so a search whose trials call as other agents reads back.
- **C# derivation.** C# derives a candidate's and a finding's design without the 64 KiB input bound, as Python and TypeScript do, so a search of a definition near the limit no longer throws `FormatException`.

### The explore report states what the search did (1.19.0)

`explore.html` describes every check kind, explains `unexposed-N` and `miss-N` issues, labels outage and release events, shows each event's virtual time and lists the rules a search does not place under "Not searched" ([#63](https://github.com/yoichiozaki/perturb/issues/63)). A decision appears only beside the `count`, `permits` or `attested` check it decides. Only the page's text changes: `explore.json`, the findings and the public API do not. A page saved before this change still opens, and a script that reads a page's text sees the new wording.

### A harness reproduces what it states (1.19.0)

An attached harness runs a saved finding again only when the definition judges each of its rules as the harness states it ([ADR 0047](adr/0047-reproduce-what-is-stated.md), [#59](https://github.com/yoichiozaki/perturb/issues/59)). What changes for a test that uses it:

- **Reproduce.** A definition with a weaker or other bound, without one of the harness's rules or goals, with a check no rule states, or with another `answers` setting is refused before any request, with a message that names the rule. Regenerate the finding, or pass `historical=True` (`historical: true` in C#) to judge it by its saved checks. Findings written by the same harness run as before. In C#, `ReproduceAsync` takes `historical` before the cancellation token: name the token if you passed it by position, and rebuild a compiled caller. C# refuses a finding file over 64 KiB or with a UTF-8 byte order mark, as the command line does.
- **Isolation.** `capabilities()`, and so every run, refuses an environment or agent whose identity the harness cannot follow: in Python a `dict`, a `list`, `None` or an instance with `__slots__` and no `__weakref__`; in C# `null` or a value type. They were not checked, so a factory could share one between arms. Return an instance of a class of your own; with slots, add `__weakref__`.
- **Rule ids.** Only ASCII letters are lowered and every other character separates words, so a text with `İ` or the Kelvin sign gets another id in the SDK that lowered it (`"İstanbul orders ship once"` is `stanbul-orders-ship-once` in both). A finding that names the old metric is refused as above.
- **Steps.** The lost reply of a deferred write is named after the write, not after the call that went first.

### One command line in three runtimes (1.19.0)

The Python, C# and TypeScript command lines read arguments by one grammar, argparse's, and write and print the same bytes ([ADR 0046](adr/0046-one-command-line.md), [#58](https://github.com/yoichiozaki/perturb/issues/58)). What changes for a script that calls them:

- **C#.** Options go before or after the path and take `--name=value`; `-h` and `--help` work after any command and exit 0. `--seed +5` and other integers with a plus sign are now a usage error (exit 2); they were read as 5. Unknown options and extra arguments exit 2 with `perturb: error: unrecognized arguments: ...` after the usage, as in Python.
- **TypeScript.** `--out -5` and a value that holds a space are read as values, an unknown option before `--help` no longer stops the help, and an invalid integer is refused where argparse refuses it, so an error after `--help` is ignored.
- **All three.** `perturb --version` prints `perturb <SDK version>`. `explore` takes `--stop-file`. A `--stop-file` of only white space is a usage error. `validate <folder>` reads only regular files, in the order of their names' code points; a folder named `*.json` is skipped and an upper-case name sorts before a lower-case one.
- **Files from .NET.** `stats.json`, `pool.json` and `comparison.json` are indented by two spaces and write floats as Python does (`1.0`, `1e-05`); `run.json` lists the record's and the design's fields in the Python SDK's order; `junit.xml` starts with `<?xml version='1.0' encoding='utf-8'?>` and self-closes an empty test case; every text file has the platform's line ends. The values do not change, so a JSON or XML reader sees the same document, and every reader still accepts the files earlier versions wrote. A tool that compared the bytes of .NET output with a stored copy needs a new copy.
- **Printed lines.** The C# command line prints its statistics and comparisons with `json.dumps`'s spacing, as the other two do. Written to a pipe or a file, Python and .NET write UTF-8 on every system; on Windows they wrote the locale's or the console's code page.

Public API: C# `Run.ToJson()` now writes the record in the Python SDK's form, and the `ToJson()` of `Statistics`, `Pool` and `Comparison` writes Python's floats. No signature changes. Records and their schemas do not change.

### Output folders claimed before any work (1.19.0)

Every writer and command line claims its output folder before it works ([ADR 0045](adr/0045-output-folders.md), [#57](https://github.com/yoichiozaki/perturb/issues/57)). `run`, `report`, `compare`, `pool`, `explore`, `compare-search`, `semantic run` and `semantic explore` now refuse a folder that holds another command's evidence after checking their arguments and before reading their input or running an arm, and exit 2 with the folder untouched; `explore` and `run` used to run every arm first and then refuse it. `run --dry-run` claims nothing. What changes for a folder you reuse:

- `semantic run` and `semantic explore` refuse a folder that holds an ordinary `run.json` or `explore.json` (or one they cannot parse), a `pool.json` or a `changes.json`; they used to replace the record and remove `finding-1.json` and `finding-2.json`. They now remove every `finding-N.json` they do not write.
- An ordinary report refuses a semantic `run.json`, and an ordinary exploration a semantic `explore.json`; both used to replace it.
- A pool still refuses `run.json` and `explore.json`, and a report still replaces a report and removes an old `pool.json` or `comparison.json`.
- A harness search's `write` removes `stage-N` folders of an earlier, longer search that hold only its files, and refuses a stage folder that holds another command's evidence before writing any stage (superseded: a harness has no stage folders since [ADR 0056](adr/0056-harness-cases.md)). Its summary counts a call that only some trials made once.
- The pytest plugin writes the k-th report of a test into `<folder>/k`, so a report that was at `<folder>/report.html` is now at `<folder>/1/report.html`.

Public API additions, none released: Python `perturb.reporting.claim(directory, output)` and the `Output` literal type, C# `Reports.Claim(string directory, string output)`, TypeScript `claim(directory, output)` and the `Output` type. Records and their schemas do not change.

### Model bodies read alike in .NET (1.19.0)

`FaultHttpHandler` reads a model body for `truncate`, `content_filter` and `malformed_arguments` as `FaultTransport` and `faultFetch` read it ([#55](https://github.com/yoichiozaki/perturb/issues/55), [ADR 0013](adr/0013-model-response-faults.md#amendment-one-reading-of-the-body-55)). Only .NET changes, and only in these cases:

- A body that repeats a property, or holds a lone surrogate outside the text it cuts, is rewritten; the client used to see an `ArgumentException` or an `InvalidOperationException`, and an arm that swallowed it passed.
- `1.0` and `1` are one index, and an object or array index, or an output item whose `type` is an object or array, ends the arm as Infrastructure Error.
- A zlib `deflate` body and a body with a coding the handler does not know are read; both used to end the arm.
- A body that does not decode reaches the client as an `HttpRequestException` whose `HttpRequestError` is `InvalidResponse`, with the error note, and leaves the effect `unknown`, so a `v3alpha1` treatment is Not Exercised and a `v1` arm whose agent swallows it passes. It used to end the arm as Infrastructure Error.

A rewritten body escapes every character outside printable ASCII as `\uXXXX`, as Python's `json.dumps` does, and no longer escapes `<`, `>`, `&`, `'`, `` ` `` and `+` as System.Text.Json's default encoder did; any JSON parser reads the same values. The public API does not change.

### Cancelled requests and joined children (1.19.0)

A request cancelled on its own while its call still owes an injection now ends its arm as Infrastructure Error ([ADR 0043](adr/0043-cancelled-requests-and-joined-children.md), [#48](https://github.com/yoichiozaki/perturb/issues/48)): a selected rule not yet recorded, such as a `fail` after a `delay` that the cancellation cut, a custom handler that had not answered, or a terminal fault that a deferral held. Such an arm used to pass or end Not Exercised without the fault its definition selected. A cancelled `delay` that is its call's last rule owes nothing and changes no verdict. A cancelled deferral now records `applied` when other calls went first while it held the call. Records and their schemas do not change.

TypeScript: `PortOptions` and `PortReadOptions` gain an optional `signal`, and a request whose signal aborted is refused before its call is counted, with its delays, deferrals and custom handlers cut short when it aborts. The `fetch`, MCP and A2A wrappers pass the signal of the request they wrap, so an aborted request is no longer delayed or answered by an injection, and `faultFetch` no longer notes its `errorNote` for a body read that the request's own abort ended. When the scenario ends, the engine aborts the children and gather members that have not finished and waits for them before the arm is judged, as Python and .NET do: a child that ignores `session.signal` now holds its arm until the deadline (Aborted, `deadline`) instead of running on into the next arm. A run whose caller aborts while the last arm stops or ends as Infrastructure Error now rejects with the caller's reason instead of returning. Python and C# APIs do not change.

### An exploration's baseline (1.19.0)

`explore` now runs the definition's control arms only, one per trial, and not its treatments, which are not candidates ([ADR 0042](adr/0042-baseline-runs-controls-only.md), [#54](https://github.com/yoichiozaki/perturb/issues/54)). A definition whose own treatment ended its run, for example as Infrastructure Error, left the later controls unrun, so its search stopped with "control incomplete" before any candidate; it now searches. Candidates, findings and `v1` `explore.json` files do not change. A `perturb.dev/v3alpha1` `explore.json` stores only the controls in `boundary.baseline`, and every reader refuses one that holds a treatment, so a `v3alpha1` exploration written before this change no longer verifies: explore again. In memory, `Exploration.baseline` (`Baseline` in C#) holds the controls only. The public API does not change.

### Refused labels and late work (1.19.0)

An operation, mark or note whose agent or name is not a label, and anything a session offers called after its arm ended, now end the arm as Infrastructure Error even when the scenario or a framework catches the exception ([ADR 0041](adr/0041-refused-labels-and-late-work-latch.md), [#52](https://github.com/yoichiozaki/perturb/issues/52)). Such a call never ran and was never recorded, so a run whose agent was named `Refund Agent` used to pass with the call missing; it now fails closed. Rename the agent to a label, a letter followed by up to 63 letters, digits, `_`, `.` or `-`, such as `refund-agent`. A treatment whose unhandled fault used to end it as Failed (`unhandled`) now ends as Infrastructure Error when a managed task that Perturb cancels then calls the session, as a task that notes its own cancellation does; catch the cancellation without calling the session. Records and the public API do not change.

### A write that raised (1.19.0)

`v1` definitions and records do not change: a write whose action raises still raises at once and records nothing ([#51](https://github.com/yoichiozaki/perturb/issues/51)). In `perturb.dev/v3alpha1`, a write that returns `Receipt.failed(error, committed)` records its commit or unknown effect before the error reaches the agent. A run whose gateway posted and then failed therefore records the commit, and a selected `response_loss` applies there, so a `committed` check may now pass or fail where it was open or wrongly violated, and a treatment that was Not Exercised may now pass or fail. The tool wrappers, the Agent Framework middleware and the MCP and A2A wire adapters return such a receipt themselves, so `v3alpha1` runs through them record these effects without a host change: each reads the commit probe once more after the error, and the effect is `unknown` when the probe raises too. The harness runs `v1` and is unchanged.

Public API changes are additive: Python `Receipt` gains a last field `error` (default `None`) and `Receipt.failed(error, committed)`; C# `Receipt<T>` gains the init-only `Error` and `Receipt<T>.Failed(error, committed)`; TypeScript `Receipt` gains an optional third constructor parameter `error` and `Receipt.failed(error, committed)`. A receipt whose error is not an exception is a host defect.

### The SDK guide in task pages (1.19.0)

The SDK guide is split by task into the pages of [`docs/guide`](guide/attach.md) ([#66](https://github.com/yoichiozaki/perturb/issues/66)). [`docs/api.md`](api.md) keeps its introduction and lists the pages, so a link to the guide itself still works, but a link to one of its sections, such as `docs/api.md#explore-faults`, now ends at the top of the index: point it at the section's page, here [`docs/guide/explore.md`](guide/explore.md). Section titles and their anchors are the same on the new pages, apart from the two "Adapters for real stacks", now the Python and C# sections of [Tool adapters](guide/tools.md) and the pages on model HTTP, MCP and A2A, and the first "Write an adapter", now "Build an adapter on a port" in [Extend Perturb](guide/extend.md). The code, records, schemas and public API do not change.

### Release hygiene (1.19.0)

CI runs every Python minor the package names, the runtimes state one release, and a release relies on a receipt of a full run ([ADR 0049](adr/0049-release-hygiene.md), [#67](https://github.com/yoichiozaki/perturb/issues/67)). What changes:

- **Python 3.14 and 3.15.** The package names them, and CI runs the core on them. The Python command line prints a usage error without color or a "maybe you meant" suggestion on every minor, and an invalid choice as `argument --variant: invalid choice: 'brokn' (choose from broken, fixed)`, choices unquoted; on 3.11 and 3.13 it quoted each choice. A script that matched the quoted form matches the unquoted one.
- **TypeScript.** An unknown command ends with `perturb: error: argument command: invalid choice: 'rn' (choose from ...)`, where it printed `perturb rn: error: invalid choice: 'rn'`. `perturb --version` and `perturb.version` say `1.0.0-preview`, where they said `0.1.0`, and `npm pack` writes `perturb-agents-1.0.0-preview.tgz`.
- **Explore schema.** `spec/explore.schema.json` refuses a `perturb.dev/v3alpha1` row without the evidence its run schema requires (times with failure domains, facts and decisions with facts or a profile) and a design without `deadline_ms`, `max_calls`, or a fault's `chance`, `start`, `end` and `limit`. Every reader already refused those documents, and every document a runtime writes still validates.
- **Azure Pipelines.** The pipeline publishes `artifacts/parity/passing/*.xml`, the JUnit of the runs that must pass; its old pattern matched no file.

What a runtime writes, apart from TypeScript's version, and the API's signatures do not change; the value of TypeScript's exported `SDK_VERSION` is the only change to the API snapshot.

### What a record and a summary keep (1.19.0)

The manifest refuses more credential forms, summaries print only the exception messages Perturb wrote, and the pytest plugin keeps a test's parameters out of its report folder ([ADR 0050](adr/0050-what-a-record-and-a-summary-keep.md), [#68](https://github.com/yoichiozaki/perturb/issues/68)). What changes:

- **Manifest.** `run` refuses a manifest value that holds an AWS temporary key, a Google, Hugging Face, Stripe, GitLab or npm token, an 86-character base64 string ending `==`, or a URL with a password, and 32 bare hex digits under a key that contains `endpoint`, `deployment`, `resource`, `account`, `api` or `service`. A host that recorded such a value now gets the usual refusal: record `fingerprint(value)` instead. A 40-digit commit, a GUID, a fingerprint, 32 hex digits under `dataset` and an endpoint without credentials still pass.
- **Summaries.** A run's summary, `assert_passed` and the harness summary name an exception that the scenario, a fault handler, a replacement, `Port.defect` or the host raised as `Type (message not shown; read the row's error)`, where they printed `Type: message`. Injected faults, refused metrics and the defects the core reports keep their message. The row's `error` (`Result.Error` in C#) still holds the exception. A test that matched a host exception's message in `assert_passed` should read the row's error instead.
- **Handler errors.** A custom handler that returns something other than `continue` or `fail` reads `The handler for 'kind' must return 'continue' or 'fail'`, without the value it returned.
- **pytest.** A report's folder is the test's id without its parameters, `-` and 8 hex digits of the id's SHA-256 digest; a parametrized test's reports move to new folders.

Records, definitions, schemas and the public API's signatures do not change.

### One wire module per runtime (1.19.0)

The wire helpers that the MCP and A2A adapters shared now live in one internal module per runtime ([ADR 0051](adr/0051-one-wire-module-per-runtime.md), [#69](https://github.com/yoichiozaki/perturb/issues/69)). The module is internal: Python's `perturb.adapters._wire`, C#'s `internal` class `Wire` and TypeScript's `wire.ts`, which neither the package index nor its exports name. Nothing a runtime writes, reads or refuses changes, and the API snapshot is unchanged. A private C# field of the semantic proposal check was renamed. An extension outside the repository is not affected; one inside it may import its runtime's wire module and still no other adapter.

### What a record registered (1.19.0)

A `perturb.dev/v3alpha1` run record and exploration state what the host registered, and an exploration carries a manifest ([ADR 0052](adr/0052-what-a-record-registered.md), [#71](https://github.com/yoichiozaki/perturb/issues/71)). `v3alpha1` is unreleased, so its shape changes without a new contract version. What changes:

- **Records.** `run.json` has `registered` after `design`, and `explore.json` has `registered` and then `manifest` after `design`; `boundary.kinds` is gone, as the registered kinds now live in `registered.kinds`. A reader refuses a `v3alpha1` document written before this change, which has neither. Rerun the definition, or explore it again, to write a new one.
- **Readers.** A row may call only a registered operation and commit, or leave unknown, only a registered write; a listed call must state its operation's registered capability; and the design must fit the registrations as the runtime's own validation requires. A host that edited records to rename operations now gets a refusal.
- **Limits.** A `v3alpha1` definition is refused with more than 256 registered operations or 64 custom kinds, before any arm runs; `v1` keeps no limit.
- **Pools and comparisons.** `pool` refuses `v3alpha1` records whose registrations differ. `comparison.json` of two `v3alpha1` records adds `registered`, and `changes.json` always has `registered` and `manifest`; [changes.schema.json](../spec/changes.schema.json) requires both, so a consumer that rejects unknown fields must accept them. `compare-search` prints their lines after the reasons. The `perturb.*` entries are never compared.
- **API.** Python adds `Registered`, `Run.registered`, `Exploration.registered`, `Exploration.manifest` and `explore(..., manifest=)`; C# adds `Registered`, `Registrations`, `RegisteredChange`, `ManifestChange`, `Run.Registered`, `Exploration.Registered`, `Exploration.Manifest`, `Comparison.Registered`, `SearchComparison.Registered` and `SearchComparison.Manifest`, and `Runner.ExploreAsync` gains a trailing optional `manifest` parameter, which is source compatible and not binary compatible; TypeScript adds `Registered`, `CustomPhase`, `Registrations`, `RegisteredChange`, `ManifestChange`, `Run.registered`, `Exploration.registered`, `Exploration.manifest` and `ExploreOptions.manifest`. `Boundary` loses `kinds` and its constructor that parameter in all three. `perturb explore` takes `--manifest KEY=VALUE`.

### Goals (1.19.0)

A `perturb.dev/v3alpha1` `min` or `max` check may state `"arm": "control"`, written after `limit` ([ADR 0053](adr/0053-checks-that-judge-only-controls.md), [#72](https://github.com/yoichiozaki/perturb/issues/72)). It judges only controls. A definition or record without it means what it meant, and `v1` is unchanged: a `v1` definition that states `arm` is refused. A reader from before this change refuses a `v3alpha1` definition or record with a goal, as it refuses any field it does not know. The Python `Check` gains `arm` as its last field, C#'s `Check` an `Arm` property and TypeScript's `Check` an `arm` member, set through `FactCheckFields`.

### Operations tried alone (1.19.0)

A `perturb.dev/v3alpha1` `explore.json` now states `boundary.alone`, after `calls`, and `boundary.omitted.alone`, after `varied` ([ADR 0054](adr/0054-operations-tried-alone.md), [#72](https://github.com/yoichiozaki/perturb/issues/72)). `spec/explore.schema.json` requires both, and every reader refuses a `v3alpha1` `explore.json` without them, so one written before this change no longer validates or verifies: explore again. A search that names no operation proposes the same candidates in the same order as before. `v1` explorations are unchanged byte for byte, and a `v1` search refuses `alone`. The size a search reserves for its counts grew from 13 to 14 times nine digits, so a search near the 96 MiB limit may end one candidate earlier. Public API changes, all additive at the source level: Python `explore(..., alone=)` and the last `Boundary` fields `alone` and `combined`; C# `Runner.ExploreAsync(..., alone:)` as a new last optional parameter, which changes the method's binary signature as `manifest` did, and the init-only `Boundary.Alone` and `Boundary.Combined`; TypeScript `ExploreOptions.alone` and the last `Boundary` constructor parameters `alone` and `combined`.

### C# factory with v3alpha1 fields (1.19.0)

C# `Experiment.Create` gains an overload whose last optional parameters are `sampling`, `tolerance`, `confidence`, `facts`, `domains` and `profile` ([#70](https://github.com/yoichiozaki/perturb/issues/70)), so a `v3alpha1` definition with them can be built in code. It validates through the same parser as JSON, so an omitted option stays absent and an explicitly empty `facts` or `domains` is refused. The earlier factory signatures remain for compiled callers; the overload that ended with `apiVersion` keeps its binary signature but loses its optional-parameter defaults, which move to the extended overload so that source calls stay unambiguous. Reflection that reads that overload's parameter defaults must read the extended overload's instead. Definitions, schemas and record behavior are unchanged, and Python and TypeScript build these definitions from their constructors as before.

### SimLedger and ReplicaView (1.19.0)

`SimLedger`, `ReplicaView`, `Entry` and the errors `RevisionConflict`, `IdempotencyConflict` and `AlreadyReversed` are new public names in the three runtimes ([#92](https://github.com/yoichiozaki/perturb/issues/92), [API](api.md#simledger-and-replicaview)). They are host-side library code over the existing session hooks: nothing a runtime writes, reads or refuses changes, and existing records verify as before. A scenario that already defines a name `SimLedger` or `ReplicaView` and imports the package's names with a wildcard now shadows or is shadowed by them; import them explicitly.

### Exploration JUnit and comparison page (1.19.0)

`explore` and the exploration writers now also write `junit.xml`, and `compare-search` and the comparison writers also write `changes.html` ([ADR 0055](adr/0055-search-reports.md), [#72](https://github.com/yoichiozaki/perturb/issues/72)). No definition, record, `explore.json` or `changes.json` changes, and no public API changes. Two behaviors change for a folder you reuse: writing an exploration replaces a `junit.xml` there, and writing a run, a pool or an exploration removes a `changes.html`, as it already removed `changes.json` and `changes.xml`. A harness stage folder may now hold `junit.xml` (since [ADR 0056](adr/0056-harness-cases.md) a harness has no stage folders). A CI job that uploads the output folder as test results now sees one failed testcase per finding; a job that reads only `explore.json` sees no change.

### Harness cases and one search (1.19.0)

The attach harness explores a request with one `perturb.dev/v3alpha1` search and can explore named cases ([ADR 0056](adr/0056-harness-cases.md), [#72](https://github.com/yoichiozaki/perturb/issues/72)). What changes for a test that uses it:

- **Folders.** `explore.json`, `explore.html`, `junit.xml` and the findings are written at the root of the search's folder; there is no `stage-1` or `stage-2`. A search of cases writes each case to a folder of its name and refuses a folder that holds `run.json`, `pool.json` or `explore.json` of its own.
- **Definitions.** Runs, explorations and findings are `v3alpha1`, and a goal is a `min` check with `"arm": "control"` instead of an `evaluator` check. `verify-search` and `compare-search` now accept a harness search. A `v1` finding written before this change is refused by `reproduce` as a drift of its goal: regenerate it, or pass `historical=True` (`historical: true`) to run it as saved.
- **Search.** The search covers the seams' faults alone and the tools' combined in one exploration, `search.exploration` (`search.Exploration`), with one control and one budget. The summary's last line is now `Searched N candidates of up to D faults, trying faults on model only alone; complete.` or names what left it incomplete and how many candidates were pending; a test that matched the stage lines must match it.
- **API.** Python removes `perturb.harness.Stage`, `Search.stages` and `Search.skipped`, and adds `Search.exploration`, `Search.cases`, `Search.case`, `Harness.case`, `Harness.cases`, `Harness.manifest`, `Tool.agent`, `attach(..., manifest=)` and `wire_tools(..., agent=)`; `explore`'s prompt is optional. C# removes `Stage`, `Search.Stages` and `Search.Skipped`, and adds `Search.Exploration`, `Search.Cases`, `Search.Case`, `Harness.Case`, `Harness.Cases`, `HarnessOptions.Manifest`, `Tool.Agent` and a `Wiring.Tool` overload that takes `agent`; `ExploreAsync`'s `prompt` is optional. The earlier `Wiring.Tool` signature remains for compiled callers.

### A host command line (1.19.0)

A team runs its harness from its own program through `perturb.host.main` or `PerturbHost.RunAsync`, gates pull requests with `.github/actions/gate`, and starts from `perturb init --agent` ([ADR 0057](adr/0057-host-command-line.md), [#73](https://github.com/yoichiozaki/perturb/issues/73)). Definitions, records, schemas and the `perturb` commands other than `init` do not change.

- **API.** Python adds the module `perturb.host` (`main`, `PROG`), `perturb.harness.MAX_MINUTES`, and `cases`, `stop`, `minutes`, `manifest` and `progress` as keyword-only parameters of `Harness.explore`, and `progress` of the core `explore`. C# adds `PerturbHost` (`RunAsync`, `ExecuteAsync`, `Prog`, `Progress`) and `Harness.MaxMinutes`, and `Harness.ExploreAsync` gains `cases`, `stop`, `minutes`, `manifest` and `progress` before its token; its 1.x signature remains as an overload, so a call that passes the token by position still compiles and binds. `Runner.ExploreAsync` gains a trailing optional `progress`, which is source compatible and changes its binary signature, as `manifest` and `alone` did. TypeScript adds `ExploreOptions.progress`.
- **Command line.** `perturb init` takes `--agent NAME` and then writes a toy agent and its host instead of the example definitions; without `--agent` it does what it did. The C# command line's argument reader moved into the core library as an internal type, so the host and the command line share it.
- **Messages.** A harness search that a stop or a time budget ended during a control now says `the search was stopped before the control finished, so no fault was explored.` instead of reporting that the agent did not pass.

### A 128 MiB limit for v3 records (1.19.0)

Every reader reads a `perturb.dev/v3alpha1` record or `explore.json` up to 128 MiB; a `v1` or `v1alpha1` record keeps its 96 MiB limit ([ADR 0058](adr/0058-record-limit.md), [#74](https://github.com/yoichiozaki/perturb/issues/74)). Every record an earlier release wrote reads as before, and no record format changes.

- **Readers.** A record over 96 MiB that is not `v3alpha1` is now refused after decoding with `Record too large: only a perturb.dev/v3alpha1 record may exceed 96 MiB` (C#: `Only a perturb.dev/v3alpha1 run may exceed 96 MiB.`); before, any file over 96 MiB was refused before decoding with `Record too large` (C#: `Run exceeds 96 MiB.`). A file over 128 MiB is refused as before, and C# now says `Run exceeds 128 MiB.` and `Exploration exceeds 128 MiB.`. A 1.x reader refuses a `v3alpha1` record or exploration between 96 and 128 MiB.
- **Search.** A `v3alpha1` search stops at 128 MiB instead of 96 MiB, so a search that ended with `omitted.size` may now record more candidates.
- **API.** `RECORD_LIMIT` (Python `perturb.reporting` and `perturb.exploration`, TypeScript) and C#'s `Run.ByteLimit` and `Exploration.ByteLimit` grow from 100,663,296 to 134,217,728. Python adds `perturb.reporting.V1_RECORD_LIMIT`, C# `Run.V1ByteLimit` and TypeScript `V1_RECORD_LIMIT`, each 100,663,296. A compiled C# caller keeps the constant it was compiled with until it is rebuilt.

### A crash on the fault is a failure in v3 statistics (1.19.0)

In `perturb.dev/v3alpha1` a treatment that ended on an unhandled fault after every rule of the design applied is evaluated and failed ([ADR 0060](adr/0060-crashes-count-in-v3-statistics.md), [#79](https://github.com/yoichiozaki/perturb/issues/79)). `v1` and `v1alpha1` records keep their numbers, and no record format or public API changes.

- **Numbers.** For `v3alpha1` runs whose treatments crash, `stats.json` reports more `evaluated` and `failed` treatments and fewer `excluded` ones, `comparison.json` and its `paired` section count those treatments on both sides, so an improvement that only lost them to crashes is no longer `improved` and `attrition` no longer warns of them, and the `assurance` of a run or a pool counts them as failures. The HTML report's rate follows.
- **Readers.** A `v3alpha1` record that declares independent sampling, holds such a treatment and was written before this change states a different `assurance`, so a reader now refuses it. Run the definition again.

### Malformed calls to fixtured Python tools (1.19.0)

The Python plain-tool adapter (`perturb.adapters.tools.instrument`) now observes a call with invalid arguments even when a read fixture is configured, as C# and TypeScript did ([#60](https://github.com/yoichiozaki/perturb/issues/60)). Such a call is recorded and can receive injected faults instead of raising `TypeError` before observation; a replaced one runs the tool, which raises its own error, and the fixture is not called. Definitions, record shapes and public signatures are unchanged.

### Failures that last in the search (1.19.0)

A `perturb.dev/v3alpha1` search places the failures that last and the outages that the definition names ([ADR 0061](adr/0061-failures-that-last-in-the-search.md), [#76](https://github.com/yoichiozaki/perturb/issues/76)). `v1` explorations and every record do not change.

- **Candidates.** A `v3alpha1` definition with an `outage` rule, or with a `fail` or `timeout` rule that has no `invocation` and a `limit` above 1, gets more candidates. They come after the earlier ones at each site, so the earlier candidates keep their numbers, but later candidate numbers, findings and `boundary` counts can move. A candidate's fault may now be `{"operation", "kind", "agent", "start", "limit"}` or `{"kind": "outage", "domain", "start", "limit"}` with `ms` and `until` when the rule has them, and its finding file is a definition with that rule.
- **Documents.** Each entry of `boundary.calls` now has `ordinal`, after `invocation`, which `spec/explore.schema.json` requires. A `v3alpha1` `explore.json` written before this change has none and is refused; explore again. `exposures` now count treatment rows, which for a rule that names one invocation is the number they counted before.
- **Comparisons.** `compare-search` takes a later finding of a failure that lasts as `masked` by an earlier finding of the single fail it contains, so a comparison that reported it `new` now passes.
- **API.** `SearchedCall` gains `ordinal` after `invocation`: a Python field, a C# positional parameter and a TypeScript constructor parameter. Code that constructs one must pass it.

### Call budgets (1.20.0)

A `perturb.dev/v3alpha1` definition may state a `calls` check, and a `v3alpha1` arm that the call cap stops after it broke one is `Failed` with the issue `exhausted` ([ADR 0062](adr/0062-call-budgets.md), [#77](https://github.com/yoichiozaki/perturb/issues/77)). `v1` definitions and records do not change, and a definition without a `calls` check runs and reads as before.

- **Definitions.** A `v1` or `v1alpha1` definition with a `calls` check is refused, and so is a `calls` check whose operation the host did not register. The error lists of unknown check kinds name `calls`.
- **Records.** `spec/run.schema.json` and `spec/explore.schema.json` accept the issue `exhausted`. A 1.19 reader refuses a record or search with it, and with a `calls` check, as an unknown issue and check kind.
- **Built-in targets.** The registry gains `search`.
- **API.** Python `Check` gains `agent` as its last field and C# `Check` the init property `Agent`; TypeScript `Check` gains `agent` and `FactCheckFields` an optional `agent`. The Python `Harness` gains `limit(operation, *, at_most)` and `limits`, and the C# `Harness` gains `Limit(operation, atMost)`.

### Findings that moved (2.0.0)

`compare-search` now recognizes a finding that shifted to a corresponding call instead of treating the shifted fault set as new ([#87](https://github.com/yoichiozaki/perturb/issues/87), [ADR 0059](adr/0059-moved-findings.md)). An exact earlier finding takes priority, but an earlier passed candidate alone does not prevent a move. Any LCS alignment can establish correspondence, but one alignment must cover all faults in the finding. Each sequence contains `(operation, agent)` for every `kind=call` event of the first control trial in that search's `boundary.baseline`, in event order. Earlier findings are claimed once, in before order, and eligible claims use the smallest invocation tuple in the later candidate's existing fault order. The later finding's broken checks must be a subset of the earlier finding's broken checks.

No moved finding is inferred when either search has no boundary. A moved finding persists, does not fail the gate, and `changes.json` names both sides: the later `finding` and `faults` and the earlier `earlier.finding` and `earlier.faults`. JUnit reports a moved finding as skipped. The `identity-precedence` vector shows that an earlier finding matched by exact identity cannot also be claimed by a move; a shifted later finding with no unclaimed earlier finding is new regardless of its checks.

`changes.json` gains `moved`; `changes.xml` gains a skipped `moved` testcase. The public API's `SearchComparison` gains the moved list and the move item gains `earlier`. Records, definitions and `explore.json` do not change. A moved finding is not fixed or unresolved.

### Reconciled facts (1.20.0)

A `perturb.dev/v3alpha1` fact names the call that reported it, and a definition may state a `reconciled` check ([ADR 0063](adr/0063-reconciled-facts.md), [#78](https://github.com/yoichiozaki/perturb/issues/78)). `v1` definitions and records and `v2` semantic records do not change.

- **Records.** Every fact in a `v3alpha1` row or search gains `call`, last, which `spec/run.schema.json` requires. A fact reported inside an operation now names its call, so records with such facts differ byte for byte. A `v3alpha1` record or search with facts written before this change has no `call` and is refused; run or explore again. The readers' pre-decode allowance grows by one value per fact. `replay` adds `call C` to a fact reported inside an operation.
- **Definitions.** The check kind `reconciled` is new. A `v1` or `v1alpha1` definition with it is refused, as is one whose operation the host did not register as a write. A `replace` rule on its operation is refused when the definition is parsed, and that refusal now reads `Operation 'x' cannot be both a read (replace) and a write (response_loss, committed or reconciled)`. The error lists of unknown check kinds name `reconciled`.
- **Hosts.** A host fact that states a call is a host defect, like one that states an anchor; the refusal now reads `Report a Fact without an anchor or a call`. A semantic profile's evaluator receives the facts without calls, so its decisions do not change.
- **Built-in targets.** The registry gains `other-tool`.
- **API.** `Fact` gains `call`: the last field in Python, the last positional parameter `int Call = 0` in C#, so code that deconstructs a `Fact` must take one more value, and a property in TypeScript, whose `FactSlots` gains an optional `call`.

### Late requests (2.0.0)

A `perturb.dev/v3` definition may hold a write's request past its call with the fault kind `late` ([ADR 0064](adr/0064-late-requests.md), [#80](https://github.com/yoichiozaki/perturb/issues/80)). `v1` definitions and records and `v2` semantic records do not change.

Rerun workloads where a timed gather delay could reorder `late` injections and multiple requests completed together. The three runtimes and readers now order each group by original call number, not by injection number ([ADR 0091](adr/0091-reference-rules-effects.md)). Which request committed can change. Do not reorder old events by hand. The schema is unchanged.

- **Definitions.** `late` is a built-in kind, so a host can no longer register a custom kind named `late`. Faults gain `calls`, their last canonical field, which only `late` takes; a canonical `late` fault without `ms` states `calls`. A `v1` or `v1alpha1` definition with `late` is refused. The refusal of a `replace` rule on a write now reads `Operation 'x' cannot be both a read (replace) and a write (response_loss, late, committed or reconciled)`, and the refusal of an unknown fault kind lists `late`.
- **Records.** The event kind `complete` is new. A 1.20 reader refuses a record with `late` or `complete` as an unknown fault or event kind. `spec/run.schema.json`, `spec/experiment.schema.json` and `spec/explore.schema.json` accept them.
- **Hosts.** A host whose agent may be held by `late` calls `settle` after the agent has finished and before it measures; the harness does. Calling it inside an operation, from a gather member or a spawned task, or while such a task can run, ends the arm as Infrastructure Error.
- **Built-in targets.** The registry gains `late-refund`.
- **API.** Python `Session.settle()` and `Fault.calls` (last field); C# `Trial.SettleAsync()` and `Fault.Calls`; TypeScript `Session.settle()` and `Fault.calls`.

### Virtual time for gather members (2.0.0)

In a `perturb.dev/v3` definition with domains, the members of one gather share the arm's clock ([ADR 0065](adr/0065-virtual-time-for-gather-members.md), [#81](https://github.com/yoichiozaki/perturb/issues/81)).

- **Hosts.** A gather member's wait on the clock outside an operation, which ended the arm as Infrastructure Error, now sleeps the member until the others wait. A `delay` at a call whose event states `gather` now lets the other members run while it holds its call, so their events may come between the delay and the call's next event, and that event is at the delay's time plus `ms`. No shipped definition delays a call in a gather. A wait inside an operation that would pass a sleeping member's wake-up ends the arm as Infrastructure Error. Waits from spawned tasks, and a member's wait while a spawned task can run, stay refused.
- **Every definition.** The 4,097th wait on the clock in one arm stops the arm (Aborted), in every definition; before, only a wait past 86,400,000 ms did.
- **Records.** A 1.20 reader refuses a timed record in which another call's event follows a `delay` injection at a gather call before that call's next event.
- **Built-in targets.** The registry gains `lease`.
- **API.** None: `session.clock.sleep` / `trial.Clock.SleepAsync` keep their signatures.

### Redelivery and same-site placement (2.0.0)

A `perturb.dev/v3` definition may deliver a write's request twice with the fault kind `redeliver`, and a `v3` search tries a call again after a fault that let it go on ([ADR 0066](adr/0066-redelivery-and-same-site-placement.md), [#82](https://github.com/yoichiozaki/perturb/issues/82)). `v1` definitions, records and explorations and `v2` semantic records do not change.

- **Definitions.** `redeliver` is a built-in kind, so a host can no longer register a custom kind named `redeliver`. A `v1` or `v1alpha1` definition with `redeliver` is refused. The refusal of a `replace` rule on a write now reads `Operation 'x' cannot be both a read (replace) and a write (response_loss, late, redeliver, committed or reconciled)`, and the refusal of an unknown fault kind lists `redeliver`.
- **Records.** A call with a `redeliver` injection may record a second `commit` or `unknown` right after its first. A 1.20 reader refuses a record with `redeliver` as an unknown fault kind. `spec/run.schema.json` and `spec/experiment.schema.json` accept it.
- **Searches.** A `v3` search whose last fault continued its call, such as a `defer` inside a gather or a custom kind that continues, now lists that call again in `boundary.calls` with `phase` and may run more candidates and report more findings. Four of the shared boundary searches count more `incompatible` placements and run the same candidates. `spec/explore.schema.json` admits `phase` on a call.
- **Command lines.** `run`, `validate` and `explore` read a definition of a built-in target with the custom kinds its host registers; only `delivery` registers one, `lost_key`.
- **Built-in targets.** The registry gains `delivery`.

### Parallel tool calls (2.0.0)

Adapters run the tool calls that a framework runs at once for one model answer as one gather ([ADR 0067](adr/0067-parallel-tool-calls.md), [#83](https://github.com/yoichiozaki/perturb/issues/83)). Definitions, records and readers do not change.

- **Agent Framework (Python).** `attach` adds `PerturbMiddleware.answers`, a chat middleware, beside the tool middleware. The calls of one answer now record `gather`, in `v1` records too, and a `defer` on one of them acts where it used to be `ineffective`, so a run or a search of an agent whose model answers with several tool calls can change. A tool of such an answer that starts a gather or runs two operations at once now ends the arm as Infrastructure Error. A host that builds `PerturbMiddleware` itself keeps the old behaviour until it adds `middleware.answers` to the agent.
- **Microsoft.Extensions.AI (C#).** `wiring.Chat(inner, configure)` is a new overload whose callback sets the tool loop's options; `wiring.Chat(inner)` stays, for compiled callers too. With `AllowConcurrentInvocation` on, the calls of one answer run as a gather; it is off by default, as in `FunctionInvokingChatClient`, and then nothing changes.
- **Capabilities.** `capabilities()` prints one more row, "Reordered parallel tool calls (defer)". Python `Capabilities` gains a trailing field `gathers` that defaults to false, and C# an init-only property `Gathers`, so the C# constructor and `Deconstruct` keep their signatures; `Wiring` gains `gather()` / `Gather()`.
- **Scripted model.** A script may return several tool calls for one answer: a list in Python, an array in C#. A Responses answer then has one `function_call` item per call and `parallel_tool_calls` true.
- **Built-in targets.** The registry gains `parallel`.
- **API.** Python `Port.member`, `Wiring.gather`, `Capabilities.gathers` and `PerturbMiddleware.answers`; C# `Port.MemberAsync` (with and without a result), `Wiring.Gather`, `Capabilities.Gathers`, the `PerturbChat.Chat` overload with `configure`, `ScriptStep.Calls` and an implicit conversion from `ToolCall[]` (`ScriptStep.Call` is the first call); TypeScript `Port.member`, whose optional last argument `{ signal }` takes a waiting call out of its answer.

### Deferrals outside a gather (2.0.0)

A `defer` waits only while another member of its gather is unfinished, and the readers refuse an applied `defer` at a call that does not state `gather` (R-GATHER-2, [#106](https://github.com/yoichiozaki/perturb/issues/106)). Definitions do not change.

- **Runs.** In a gather whose other members have all finished, a gather of one included, a deferred call keeps its place: a spawned task's call, or any other call queued meanwhile, no longer goes first, and the deferral is `ineffective`. A run that relied on that reordering can go from Failed to Not Exercised. A gather with another unfinished member, and the tool calls of one model answer, behave as before.
- **Records.** A `v3` record with an applied `defer` at a call without `gather` is refused with `A defer is applied only at a call in a gather`, so `replay` of such a record, which only the case above could produce, exits 2. `v1` records state no exposure and read as before.

### Model and protocol faults (2.0.0)

The HTTP adapters gain the custom kinds `unknown_tool`, `wrong_type_arguments`, `repeated_call`, `refusal`, `stream_error`, `unauthorized` and `forbidden` ([ADR 0068](adr/0068-model-and-protocol-faults.md), [#84](https://github.com/yoichiozaki/perturb/issues/84)). Definitions, records and readers do not change.

- **Registrations.** Python `INTERVENTIONS`, C# `FaultHttpHandler.Faults` and TypeScript `INTERVENTIONS` hold the seven kinds. A host that registers a kind of its own under one of these names beside them must rename it.
- **Searches.** With the HTTP kinds registered, a search offers the seven kinds at every Chat Completions or Responses request, so it runs more candidates, may report more findings, and may reach its budget sooner. A search record lists the offers of each call, so one written before this change still verifies. The streamed answer of `conformance/explore-model.json` has 42 candidates where it had 21.
- **Retried statuses.** `fail`, `server_error`, `rate_limit` and `overloaded` carry `retry-after-ms: 1` where they carried `0`, so the Python and Node.js OpenAI SDKs retry after a millisecond rather than after their own back-off, and a run with retries ends sooner. Pass `retry_after=False` / `RetryAfter = false` / `retryAfter: false` to send them without retry headers and keep each SDK's own back-off, as the previous headers did.
- **API.** Python `FaultTransport(..., retry_after=True)` and `wire_model(..., retry_after=True)`, keyword arguments with defaults; C# `FaultHttpHandler.RetryAfter`, an init-only property, so the constructor keeps its signature, and the overload `wiring.Model(inner, operation, retryAfter)` beside `wiring.Model(inner, operation = "model")`, which compiled callers keep; TypeScript `FaultFetchOptions.retryAfter`.

### JSON-RPC errors and paged tool lists (2.0.0)

The MCP wire adapters gain the custom kind `rpc_error`, and the operations of an MCP server can come from every page of its tool list ([ADR 0069](adr/0069-rpc-errors-and-paged-tool-lists.md), [#84](https://github.com/yoichiozaki/perturb/issues/84)). Definitions, records and readers do not change.

- **Registrations.** Python `perturb.adapters.mcp.INTERVENTIONS`, C# `McpWireHandler.Faults` and TypeScript `INTERVENTIONS` of the MCP module hold `session_lost` and `rpc_error`. A host that registers a kind of its own called `rpc_error` must rename it, as the reference hosts did (`server_rpc_error`): whichever mapping comes later wins.
- **Searches.** With the MCP kinds registered, a search offers `rpc_error` at every tool call through the wire adapters, so it runs more candidates and may report more findings: a write that the agent asks again after an error.
- **Tool lists.** `operations()` and `McpTools.Operations` now accept a list of every page of a `tools/list` result, in order. A single page with a `nextCursor` is still refused. A C# JSON object with both `tools` and `name` is now refused, as in Python.
- **API.** C# gains the overload `McpTools.Operations(IEnumerable<(string? NextCursor, IEnumerable<(string Name, bool? ReadOnlyHint)> Tools)> pages, registered)`; the other overloads keep their signatures. Python and TypeScript take the pages in the argument they had.

### Canceled and waiting A2A tasks (2.0.0)

The A2A wire adapters gain the custom kinds `task_canceled` and `task_input_required`, and their answers about a task that a fault answered follow its state ([ADR 0070](adr/0070-a2a-tasks-canceled-or-waiting.md), [#84](https://github.com/yoichiozaki/perturb/issues/84)). Definitions, records and readers do not change.

- **Registrations.** Python `perturb.adapters.a2a.INTERVENTIONS`, C# `A2AWireHandler.Faults` and TypeScript `INTERVENTIONS` of the A2A module hold four kinds, all but `task_failed` in the `response` phase. A host that registers a kind of its own with either new name must rename it: whichever mapping comes later wins.
- **Searches.** With the A2A kinds registered, a search offers both new kinds at every delegated call, two more candidates per message site and four more on the reference A2A hosts, which try 55 single faults in `safety.json`.
- **Task methods.** The terminal-state error of `SubscribeToTask` now names the task's state, `TASK_STATE_CANCELED` for a canceled task. About a task that waits for input, `CancelTask` and `SubscribeToTask` answer as described in the ADR, without reaching the agent.

### Repeated calls in stored conversations (2.0.0)

After `repeated_call` changed a Responses answer, the model transports state the copy in a later Responses request that answers it without stating it ([ADR 0071](adr/0071-repeated-calls-in-stored-conversations.md), [#84](https://github.com/yoichiozaki/perturb/issues/84)). Definitions, records, readers and APIs do not change.

- **Requests.** In an arm where `repeated_call` was applied to a Responses answer, the service can now receive a request with one more `input` item than the client sent: `{"type": "function_call", "call_id", "name", "arguments"}`, before the first output that answers the copy or its call. A host that asserts on the exact bytes its model server receives sees it. Every other request is sent as the client wrote it.
- **Searches.** A client that continues a stored response, such as Agent Framework .NET, used to end every `repeated_call` candidate on the Responses API as Infrastructure Error, so its searches were `incomplete` (exit 3). They now complete, and a broken agent's `repeated_call` finding appears where it was hidden.

### A cut the client never read (2.0.0)

The HTTP adapters report `cut` applied when the client reads up to it, ineffective when the client closes the body first, and leave it `unknown` when neither happens while the arm runs ([ADR 0072](adr/0072-a-cut-the-client-never-read.md), [#84](https://github.com/yoichiozaki/perturb/issues/84)). Definitions, records and readers keep their shape.

- **Outcomes.** A `cut` was applied as soon as the adapter returned its response. A `perturb.dev/v3` arm whose agent never reads a cut body, or closes it before the cut, used to pass; it is now Not Exercised with `unexposed-N`, and a search marks that candidate `ineffective` or `incomplete`. An agent that reads every answer, as the OpenAI SDKs and the reference hosts do, keeps its records.
- **Timing.** The report comes from the client's read or close, so a host that inspects the record between returning a cut response and reading it sees the effect unreported. A TypeScript response whose status cannot carry a body gets the error at once, and its cut is applied then.
- **API.** `Port` gains `try_expose(attempt, rule, applied)` (C# `TryExpose`, TypeScript `tryExpose`), which reports as `expose` does unless the arm has ended, reached its deadline or is stopping, and then returns false. `expose` keeps its behavior.

### A replacement that changed nothing (2.0.0)

A replacement, or the fixture an adapter calls inside it, can raise `perturb.Unchanged()` (C# `UnchangedException`, TypeScript `Unchanged`) to say that its value equals what the real read returns ([ADR 0073](adr/0073-a-replacement-that-changed-nothing.md), [#84](https://github.com/yoichiozaki/perturb/issues/84)). Replacements that never raise it keep their behavior and records.

- **Records.** In `perturb.dev/v3` the `replace` injection is then `ineffective` with `stop: false`, the call goes on to its later rules and its real action, and the treatment is Not Exercised with `unexposed-N` unless a later effect fails a check. An earlier reader held a `replace` to `applied` and `stop: true`.
- **Readers.** A `replace` may now be `applied` or `ineffective`, and readers refuse one whose `stop` differs from whether it is `applied`. Every earlier record satisfies that.
- **`v1`.** A `v1` or `v1alpha1` record cannot say it, so the signal ends the arm as Infrastructure Error.
- **Wire adapters.** A read whose fixture raises it is sent: the server or remote agent runs it, and an MCP `rpc_error` on the same read can then act.

### Late requests over the wire adapters (2.0.0)

The MCP and A2A wire adapters complete a request that `late` held ([ADR 0064](adr/0064-late-requests.md#amendment-late-requests-over-the-wire-adapters-105), [#105](https://github.com/yoichiozaki/perturb/issues/105)). Definitions, records, readers and public API keep their shape.

- **Records.** A held write over a wire adapter used to complete without a commit in C#, and in TypeScript when the client had aborted the request's signal: the adapter sent the client's request, which the client had disposed or aborted. It now commits as the server commits it, so a `perturb.dev/v3` treatment with `late` on a wire write may now fail a check where it passed, or pass where it was Not Exercised.
- **What reaches the server.** The completion is a copy of the request, sent through the adapter's inner transport without the client's signal or cancellation. It keeps the method, URL, HTTP version and body, and drops the fields of one connection (`Connection`, `Content-Length`, `Keep-Alive`, `Proxy-*`, `TE`, `Trailer`, `Transfer-Encoding`, `Upgrade`) and those that `Connection` names; Python used to send them as the client did. Its answer is read whole and discarded.
- **Lost sessions.** A held MCP tool call whose session `session_lost` ended is answered 404 without being sent, as every later request in that session is; its commit probe decides the effect.

### Canonical evidence bytes (2.0.0)

A `perturb.dev/v3` run record and exploration now have one byte representation, stated by the [contract](../spec/contract.md#canonical-evidence-bytes) instead of by what Python's serializer wrote ([ADR 0080](adr/0080-canonical-evidence-bytes.md), [#95](https://github.com/yoichiozaki/perturb/issues/95)). No field, value, verdict or validation rule changes, and `v1alpha1`, `v1` and `v2` documents keep their bytes.

- **What moves.** The `design` of a `v3` `run.json`, the `design` of its `explore.json` and each `v3` `finding-N.json` write their fields in one order, `apiVersion` first and `faults`, `checks` and `facts` before `trials`. A run's `metrics` are in ordinal order instead of the order the scenario returned them. `manifest` stays last, with its keys in ordinal order.
- **Layout.** `finding-N.json`, `changes.json`, `stats.json`, `pool.json` and `comparison.json` of `v3` input are written without whitespace, where they were indented. The JSON inside its HTML reports has the same form.
- **Readers.** They accept any field order and whitespace.
- **Hashes and byte comparisons.** A digest or golden copy made from `v3alpha1` evidence matches no `v3` file. Run the [migrated definition](#migrating-from-1x-to-20) and keep the new one. Never edit a record by hand to match.
- **Comparing runtimes.** Compare the bytes before the top-level `,"manifest":` and, separately, the manifest entries that do not start with `perturb.`. Do not strip the manifest whole: a different `model` or `prompt` is a different system. Find the field by structure, because a metric may also be named `manifest`.
- **Schemas.** The order of `properties` in `spec/experiment.schema.json` and `spec/run.schema.json` changed to state the field order. JSON Schema gives that order no meaning, so what they accept is the same.
- **Numbers.** Rates and intervals in the derived `v3` files use ECMAScript's form (`1`, `1e-7`), where they used Python's (`1.0`, `1e-07`); every number in a run or an exploration is an integer. Printed lines and files derived from `v1` records keep Python's form.

### SARIF logs (2.0.0)

`run`, `report`, `compare`, `explore` and `compare-search` take `--sarif`, and the writers an optional SARIF path ([ADR 0082](adr/0082-sarif.md), [#96](https://github.com/yoichiozaki/perturb/issues/96)). Definitions, records and readers keep their shape, and a command without the flag writes the files it wrote before.

- **Output folders.** Every writer removes a `report.sarif`, `explore.sarif` or `changes.sarif` it does not write, as it removes `comparison.json`, so a file of that name kept in an output folder goes with the next report.
- **API.** Python `report`, `report_exploration` and `report_search_comparison` gain the keyword `sarif`; C# `Reports.Write`, `WriteExploration` and `WriteSearchComparison` gain overloads that take `string? sarif`; TypeScript `report`, `reportExploration` and `reportSearchComparison` gain an optional `SarifOptions`. Existing calls compile and behave as before.
- **Usage.** The usage text lists `[--sarif]` and a paragraph on it, in the three command lines.

### perturb migrate (2.0.0)

The three command lines gain `perturb migrate PATH [--check] [--out PATH]` ([ADR 0083](adr/0083-migrate.md), [#96](https://github.com/yoichiozaki/perturb/issues/96)). It writes a `v1alpha1`, `v1` or `v3alpha1` definition, a `v3` one that states no `sampling`, or a `perturb.dev/v2` plan of one case, in `perturb.dev/v3`, and prints each change that can alter its verdict. Definitions, records, readers and the public API keep their shape.

- **What to do.** Run `perturb migrate experiments --check` to see what would change, then `perturb migrate experiments` to rewrite the files that change, or `--out` to write them elsewhere. Run each migrated definition broken and fixed and compare the exit codes with the old ones before committing: the lines name what may change, and a run shows whether it did. The shipped `v1alpha1` and `v1` definitions and `v2` plans of one case all keep their exit codes.
- **Records.** Migrate refuses a record. Keep old records as they are; `replay`, `report` and `compare` read them under their own contract.
- **Usage.** The usage text and the choice list of an unknown command name `migrate`, in the three command lines.

### Schemas for the derived files (2.0.0)

[`spec/stats.schema.json`](../spec/stats.schema.json), [`spec/pool.schema.json`](../spec/pool.schema.json) and [`spec/comparison.schema.json`](../spec/comparison.schema.json) state the shapes of `stats.json`, `pool.json` and `comparison.json` ([#95](https://github.com/yoichiozaki/perturb/issues/95)). No writer, reader, file or exit code changes: the schemas describe what every 1.x version writes, for `v1` and `v3` records alike.

- **References.** `pool.schema.json` and `comparison.schema.json` refer to `stats.schema.json` by that name, as `explore.schema.json` refers to `run.schema.json`, so a validator needs the three in one registry or folder.
- **Conditions.** Beyond types and ranges the schemas relate fields that depend on each other, for example that nothing evaluated has no rate, that an `exact` comparison has no interval, and that `improved` has a negative difference. The [contract](../spec/contract.md) lists the relations no schema can state.

### Reproducible NuGet packages (2.0.0)

One commit packs to the same `.nupkg` bytes in any git checkout with the same .NET SDK ([#41](https://github.com/yoichiozaki/perturb/issues/41)). The packages hold the same files and APIs as before.

- **Times.** Every file in a package carries 2000-01-01T00:00:00Z instead of its file's time. Set `DeterministicTimestamp` (seconds since 1970) or `SOURCE_DATE_EPOCH` to choose another, or `DeterministicTimestamp=false` for the files' own.
- **Paths.** A Release build in a git checkout sets `ContinuousIntegrationBuild`, so the assemblies and their symbols name source files under `/_/` instead of the checkout's path, as do stack traces of a Release build of the repository. A Debug build, and a copy without `.git`, keep the real paths.

## Migrating from 1.x to 2.0

2.0.0-rc.1 freezes `perturb.dev/v3`: the last `v3alpha1` under its own name, with `sampling` required ([ADR 0092](adr/0092-the-v3-freeze.md), [#96](https://github.com/yoichiozaki/perturb/issues/96)).

1. **`v1` and `v1alpha1` definitions and records** run and read as before, in every 2.x release. Nothing needs to change. To use what `v3` adds, run [`perturb migrate`](guide/ci.md#migrate-definitions) and read the lines it prints: each names a change that can alter the verdict.
2. **`v3alpha1` definitions** need `perturb migrate <file or folder>` once. It changes the `apiVersion`, keeps every other field and adds `"sampling": "scripted"` where a definition stated none. Every other command, the parsers and the harness refuse such a definition with one line that names `perturb migrate`. Findings that a search or a harness wrote are definitions too.
3. **`v3alpha1` records and searches** are not read any more, a harness baseline and a search to resume included. Keep Perturb 1.20, the last version that reads them, beside old evidence, or run the migrated definitions again and accept new baselines. Never relabel a record.
4. **A `v3` definition states its `sampling`.** Python `Experiment(..., api_version=V3)` takes `sampling="scripted"` or `"independent"`, C# `Experiment.Create(..., apiVersion: Experiment.V3)` takes `sampling:`, and TypeScript's constructor and `parse` the same field. Use `independent` only when trials are independent samples of one system, as with a live model.
5. **Declared sampling changes the statistics**, never an arm. A definition that stated none and now says `scripted` has no Wilson interval, `compare` judges it by the exact method and calls an improvement with attrition insufficient, and `pool` refuses `--bound`. The harness states `scripted`, so this holds for its runs of several trials.
6. **Campaigns.** A plan holds the digest of its definition, which the new version name changes. Plan a campaign of a migrated definition again.
7. **Constants.** The value of `V3` is `perturb.dev/v3`. It is a C# `const`, which the compiler copies, so rebuild what uses it.
8. **Packages.** The release candidate is `2.0.0rc1` for Python and `2.0.0-rc.1` for NuGet and npm; the TypeScript version no longer ends in `-preview`.

The `semantic` commands are gone, and with them the functions that only they needed: Python's `run_semantic` and `explore_semantic`, C#'s `Semantic.RunAsync` (with the class `Semantic`) and `SemanticSearch.ExploreAsync`, and TypeScript's `runSemantic`, `exploreSemantic`, `SemanticOptions`, `SemanticScenario` and `SemanticSearchOptions`. Every case they ran is a `v3` definition that names the profile, with the same decisions and the statistics, reports and pools of any run.

| 1.x | 2.0 |
|---|---|
| `perturb semantic run plan.json` | `perturb migrate plan.json --out definition.json` once, then `perturb run definition.json` |
| `perturb semantic explore pairs.json` | one definition per case, such as [`pair-preserve.json`](../experiments/profiles/pair-preserve.json) and [`pair-change.json`](../experiments/profiles/pair-change.json), each run on its own |
| `perturb semantic verify run.json` | `perturb replay run.json`, which prints the same lines |
| `perturb semantic verify-search explore.json` | `perturb verify-search explore.json`, which prints the same lines |
| `run_semantic(plan, scenario=f)`, `Semantic.RunAsync`, `runSemantic` | `run(definition, host, ...)` where the host gives `f` the arm's tape, `Tape(session)` / `new Tape(trial)` ([a profile of your own host](guide/facts.md#a-profile-of-your-own-host)) |

`SemanticPlan`, `SemanticRun` and `SemanticSearch` still read what 1.x wrote, and every later 2.x release does ([corpus](#compatibility-corpus)). `report`, `compare`, `pool` and `compare-search` still refuse `v2`, which holds no statistics, and no command replaces a `v2` file in its output folder. `claim` no longer knows the output `semantic`, Python's `Tape` takes only the session, and the shipped plans under `experiments/semantic` are now the definitions [`refund-stale.json`](../experiments/profiles/refund-stale.json), [`grounded-policy.json`](../experiments/profiles/grounded-policy.json), [`delegated-approval.json`](../experiments/profiles/delegated-approval.json) and the two above.

`perturb migrate` now keeps the `script` of a distilled definition, which it used to drop without a word, in all three runtimes. A C# refusal is one line even when the file names a field with a line break.

## Migrating from 0.1.0
1. Old definitions run unchanged. A `v1alpha1` definition executes under v1 with the default 300,000 ms deadline and produces a v1 record. `perturb validate` marks it as legacy.
2. To move a definition to v1, change `apiVersion` to `perturb.dev/v1`. Add `deadline_ms` if an arm can take more than five minutes.
3. Old records stay valid evidence. `replay`, `report` and `compare` read them, and re-emitting a record keeps its original version, because relabelling would alter evidence.
4. Compare an old record with a new one only when the definitions are otherwise identical. A changed check or fault makes the comparison meaningless, whatever the statistics say.
5. In code, `Run` gained `manifest` (Python) / `Manifest` (C#), and `run`/`RunAsync` gained an optional `manifest` argument. Code that only reads outcomes needs no change.
6. Evaluators are named. Python `run(evaluators=...)` takes a mapping instead of a tuple, and the C# `Runner` constructor takes an `IReadOnlyDictionary<string, Evaluator>` instead of an `IEnumerable<Evaluator>`. Give each evaluator a name, register it under that name, and add `{"kind": "evaluator", "name": ...}` to the definition's checks; the definition must then use `perturb.dev/v1`. A registered evaluator without a check, or a check without a registered evaluator, fails before any trial runs.
7. Python `evaluate(...)` takes the same `evaluators` mapping.
8. The C# `Statistics` and `Comparison` records gained fields (`Planned`, `Suppressed`; `Method`, `Warnings`), so their positional constructors changed. Code that calls `Statistics.Compute` and `Comparison.Compute` needs no change. `Comparison.Compute` and Python `comparison` now reject records of different executable definitions with `ArgumentException` / `ValueError`.
9. Exit code 3 is new: a run with no violated check that still did not pass (Aborted, Infrastructure Error, Not Exercised, Inconclusive) used to exit 1. CI steps that treated any non-zero code as failure need no change.
10. A host defect that a framework swallowed, such as calling an unregistered operation, used to leave the arm's outcome to the checks. It now ends the arm as Infrastructure Error. Fix the wiring the message names.

Records that 0.1.0 wrote with unnamed evaluators remain readable: their evaluator issues are numbered after the checks, and readers accept them as host-attested.

## Compatibility corpus

[`conformance/corpus/v1alpha1/`](../conformance/corpus/v1alpha1) freezes the six 0.1.0 definitions and the records both languages wrote from them. The test suites read every record, check that writing it back reproduces the same JSON document, and check that each definition migrates to v1. Each future contract version adds its own frozen directory before release.

[`conformance/corpus/v1/`](../conformance/corpus/v1) freezes records that the 1.0.0 CLIs and reference agents wrote, before the verdict field existed: the four scripted simulations in both variants, four edge cases (a call budget, a missed injection, a missing metric and a call window), the scripted model-outage agent with a custom fault kind, and a live record with `provider_error` notes. The test suites read every one, check that writing it back reproduces the original document plus only the derived `verdict`, and check that verdict.

[`conformance/corpus/v2/`](../conformance/corpus/v2) freezes the semantic evidence of 1.20, the last release that wrote any: the four plans that 1.x shipped, and 89 runs and 8 searches. They are the 65 shared cases of the three simulated profiles, runs of two and four trials, arms that a stop, a deadline, a defect or an unhandled fault ended, the 13 proposal cases that the real OpenAI SDKs ran, and searches that were complete, cut by their budget, stopped and empty. The three command lines of 1.20 wrote the same bytes, so the corpus holds each file once. The three test suites read every file, write it again byte for byte and check that `replay` or `verify-search` prints what 1.20 printed of it ([`semantic-lines.json`](../conformance/semantic-lines.json)).

[`conformance/corpus/v3/`](../conformance/corpus/v3) freezes what the three command lines of 2.0.0-rc.1 wrote: 15 definitions run in both variants by each runtime (90 records), and 6 of them searched in both variants by each (36 searches). They cover facts, committed attempts, late and redelivered requests, outages and waits in virtual time, a parallel gather, call budgets, goals, an independently sampled run with its assurance, the three profiles that the command lines simulate, a rule that never fires and one that changes nothing. Its definitions also hold a search's finding and a distilled script. The three test suites read every file and write it again byte for byte, and `conformance/compare.py` gives each runtime's files to another's command line.

`conformance/corpus/SHA256SUMS` lists the digest of every corpus file, and `conformance/fitness.py` fails when one changed, went or is not listed. Every later reader must accept them, so change a reader, never a file.

## Upgrade procedure

Archive the current definitions, records, package versions and dependency locks. Install the new packages side by side. Validate the definitions with the new CLI, list what the current contract changes with `perturb migrate <folder> --check`, replay the archived records, then re-run controls and treatments in an isolated environment and compare with `perturb compare`. Roll back to the archived packages if any difference has no explanation in the change log.

## Dependencies and licenses

The core packages have no runtime dependencies. The optional pieces and their licenses are listed in [THIRD-PARTY-NOTICES.md](../THIRD-PARTY-NOTICES.md). Every Python lock (`python/dev.lock`, `integrations/*/requirements.lock`) pins SHA-256 hashes and is generated with `uv pip compile --universal --generate-hashes`. Some package mirrors add MD5 hashes; remove them so that only SHA-256 remains. The adapter, test and integration projects restore from `packages.lock.json` files in locked mode; the core .NET projects have no package dependencies. Before upgrading a dependency, review its license and support status, regenerate the lock, and install it from a fresh environment with `--require-hashes`.

The packages are MIT-licensed ([ADR 0004](adr/0004-license.md)).

## Release process

[`scripts/qualify.py`](../scripts/qualify.py), which every CI definition calls, builds the packages and checks them. A release candidate needs:

1. a green run of `.github/workflows/self-hosted.yml` (Windows and Linux) or `ci.yml` (Windows, Linux and macOS) on the exact commit;
2. packages built from that commit by `qualify.py`, which also runs `conformance/install.py` on them in a clean environment;
3. the SHA-256 checksums of those packages, which CI runs print, recorded in [development status](development-status.md);
4. an entry in [CHANGELOG.md](../CHANGELOG.md).

The wheel is reproducible: because every text file is checked out with LF line endings, the same commit gives a byte-identical wheel on Windows and Linux. The NuGet packages are reproducible with the same .NET SDK on one system: their files carry a fixed time, which `DeterministicTimestamp` or `SOURCE_DATE_EPOCH` can change, and a Release build in a git checkout maps the checkout's path to `/_/`; `conformance/reproducible.py` checks it from a second checkout ([#41](https://github.com/yoichiozaki/perturb/issues/41)).

Nothing is signed, attested or published yet. [The release workflow](releasing.md#the-release-workflow) publishes a verified run's packages to PyPI, nuget.org and npm with Trusted Publishing and provenance attestations, once the owner has set up the registry accounts, environments and Trusted Publishers that it needs; the [roadmap](../ROADMAP.md) lists them as owner actions.
