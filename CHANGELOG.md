# Change log

## Unreleased

### Added

- `run.json` has a top-level `verdict`: `passed`, `violation` or `incomplete`, the CLI exit code 0, 1 or 3 as a word, so CI systems and dashboards can read the result without re-deriving it from the rows (roadmap 1.1.5, [ADR 0007](docs/adr/0007-verdict-field.md)). Both SDKs write it, `run.verdict` / `run.Verdict` return it, and both readers recompute it and reject a record whose verdict does not match its rows. Records written by 1.0.0 have no verdict and stay readable; re-emitting one adds it.
- [`conformance/corpus/v1`](conformance/corpus/v1) freezes definitions and records written by 1.0.0, read by both test suites.
- The hosted CI matrix runs on every push to `main` (Windows, Linux and macOS) and on pull requests (Windows and Linux), and prints package checksums.
- The reference refund hosts run the Responses API offline: `--model scripted --api responses` answers through a scripted stand-in that stores each response and follows `previous_response_id`, in both languages (roadmap 1.1.2). `conformance/adapters.py` runs every experiment and variant on both APIs and checks that the records match across languages and APIs. The one difference it allows is the extra model call that Agent Framework Python makes after a failed model request on the Responses API, which the live records show too.
- Tool adapters take fixtures, so a `replace` fault gives the model a realistic but wrong answer in the tool's own shape instead of the fault's label (roadmap 1.1.4, offline part): Python `PerturbMiddleware(..., fixtures={"tool": fn})` and C# `trial.Instrument(tools, commits, fixtures)` with the new `ToolFixture` delegate. A fixture receives the label and the call's arguments; the adapter passes its value through the tool's own result parser or serializer. Python's `session.read` gained `replacement=`, the hook C# `trial.ReadAsync(name, read, replacement)` already had.
- A third reference experiment, [`stale-status.json`](integrations/agents/stale-status.json): the refund acknowledgement is lost and the status check then answers `none`. With the scripted model, the guarded variant, which relies on that check, fails in both languages; with the bare label it would pass.
- Three more agent frameworks, tested offline with the scripted model (roadmap 1.1.1): the OpenAI Agents SDK and LangGraph in Python, Semantic Kernel in C#, each in its own hash-locked host under [`integrations`](integrations). A framework-neutral Python adapter, `perturb.adapters.tools.instrument(session, tools, commits=..., fixtures=...)`, wraps plain async tool functions and keeps their names, signatures and docstrings, so `function_tool`, `ToolNode` and `StructuredTool` build the same tools. Semantic Kernel takes `trial.Instrument` functions through `AsKernelFunction`. `conformance/adapters.py` runs every reference experiment and variant through every framework, language and API host in parallel, and requires identical records; it also checks that a call budget running out inside a tool call aborts identically on every host. [Integrations](docs/integrations.md#other-frameworks) lists where the frameworks differ, such as the tool error text the model sees. The LangGraph host turns LangSmith tracing off, and the OpenAI Agents SDK host turns its trace export off, so neither sends prompts or tool results out.
- Microsoft Foundry prompt agents, tested offline (roadmap 1.1.3): [`integrations/foundry`](integrations/foundry) runs the refund agent through Agent Framework's `FoundryAgent`, with `PerturbMiddleware` on the client-side function tools and `FaultTransport` under the project's OpenAI client through an `AIProjectClient` subclass. A scripted stand-in for the project's Responses endpoint holds the agent definitions and rejects tool declarations or instructions sent with an agent reference, as the service does. The records equal the Agent Framework host's on the Responses API. `--provision <deployment>` creates the agents in a real project; the live path has not been run. [Integrations](docs/integrations.md#microsoft-foundry-agent-service) lists what runs inside the service and stays out of reach.
- `perturb pool` combines up to 100 records of one definition that differ only in their seed into `pool.json`, so more than 100 trials can bound a rare failure (roadmap 1.2.1, [ADR 0008](docs/adr/0008-pooled-and-paired-statistics.md)). It refuses records of different definitions, variants or host manifests, warns with `repeated_seed` when two records repeat the chance draws, exits with the worst record's code, and with `--before` compares two pools. In code: Python `pool(runs)` and `report_pool(after, directory, before=)`, C# `Pool.Compute(runs)` and `Reports.WritePool(after, directory, before)`; Python `comparison` and C# `Comparison.Compute` also take lists of records. [Pooling runs](docs/measurement.md#pooling-runs) states the independence assumptions.
- `perturb run --seed N` overrides the definition's seed, in both CLIs.
- `comparison.json` has a `paired` object (roadmap 1.2.2): it pairs the trials both sides share and gives the discordant counts, Newcombe's (1998) method 10 interval for the paired difference, an exact McNemar p-value and its own verdict. When the same tasks fail on both sides, it can detect a change that the unpaired interval cannot. The top-level verdict is unchanged. C# `Comparison` exposes it as the init-only `Paired`. The report's change summary shows a paired line.
- [`conformance/soak.py`](conformance/soak.py) runs both SDKs side by side in long-lived processes and holds them to memory, latency and leak budgets: retained memory and peak resident memory may not grow, processor and wall time per iteration may not double, and finished runs may not leave tasks, timers or threads behind; every record must equal the first of its kind (roadmap 1.2.3). `scripts/qualify.py` runs it for 40 s; `--seconds` sets the length of a long run.
- [`conformance/limits.py`](conformance/limits.py) makes each SDK write the largest record a run can produce (75.7 MiB) and read the other's, and requires the two records to match. `scripts/qualify.py` runs it.
- `perturb explore` searches the faults a definition allows for minimal fault sets that break its checks (roadmap 1.3.1, [ADR 0009](docs/adr/0009-fault-exploration.md)). It runs the definition once, puts `fail`, `timeout` and `response_loss` on every call they can affect and each of the definition's other faults on every call of its operation, extends passing candidates breadth first up to `--depth` faults, skips supersets of a finding, and stops after `--budget` candidates. It writes `explore.json` ([schema](spec/explore.schema.json)) and a reproducing definition, `finding-N.json`, per finding, and exits 1 when it finds one. In code: Python `explore()` and `report_exploration()`, C# `Runner.ExploreAsync` and `Reports.WriteExploration`, with the `Exploration` and `Candidate` types. Both CLIs write identical files; `conformance/compare.py` checks them byte for byte against each other and against [`conformance/explore.golden.json`](conformance/explore.golden.json).
- [`experiments/explore/refund.json`](experiments/explore/refund.json), a refund definition with only the safety rule (at most one refund), from which the search rediscovers the lost-acknowledgement defect.
- `explore.html`, a standalone report of an exploration that both CLIs and both writers produce beside `explore.json`, byte for byte the same (roadmap 1.3.2). It maps every call the agent made against every effect, shows the control and treatment traces of each candidate side by side, and lists the candidates in the order they ran; `#candidate-N` links to one. It opens offline under the same Content Security Policy as `report.html`. Each candidate in `explore.json` gains `evidence`: the rows, in the `run.json` row shape, of the first trial that shows its verdict.
- Exploration of agents that vary (roadmap 1.3.3, [ADR 0010](docs/adr/0010-exploring-agents-that-vary.md)). Faults go only on calls every trial made; `explore.json` lists the others under `varied`, and the report shows them beside the fault map. Each candidate has `treatments`, the counts of its treatments that passed, failed and missed a fault, so a finding carries its observed rate. Python `Treatments` and `VariedCall`, C# `Treatments` and `VariedCall`, `Candidate.treatments` / `Candidate.Treatments` and `Exploration.varied` / `Exploration.Varied`.
- Concurrent calls with a deterministic order (roadmap 1.4.2, [ADR 0011](docs/adr/0011-concurrent-calls.md)). Python `await session.gather(*works)` and C# `await trial.GatherAsync(works)` run work at once, such as parallel tool calls, and return the results in order. An operation of a member starts only when every member waits for one or has finished, the first member first, so the order does not depend on timing and is the same in both languages. The new built-in fault kind `defer` (`perturb.dev/v1` only) makes a call wait until no other member runs or waits for an operation, which reproduces races such as a lost update. Readers accept a commit after a call that `defer` let other calls pass.
- A fifth scripted simulation, `cart`, with [`experiments/cart.json`](experiments/cart.json): two items added at once, where the broken agent's blind save loses one when the other add runs in between, and the fixed agent saves only if the cart is still the version it loaded.
- A `cut` fault at the HTTP seam stops a model response partway (roadmap 1.4.1). `FaultTransport` and `FaultHttpHandler` send the real request and return the real status and headers, but the body stops after half of its bytes with the library's own error: `RemoteProtocolError` in httpx and httpx2, `HttpIOException` (`ResponseEnded`) in .NET. A streamed completion yields its first chunks and then fails without a retry; the OpenAI SDKs retry a request that was not streamed as a lost connection. Enable it with `INTERVENTIONS` or `FaultHttpHandler.Faults`, like the other HTTP kinds ([stream cuts](docs/integrations.md#stream-cuts)).

### Changed

- `defer` is a built-in fault kind, so a custom kind of that name is now refused.
- A candidate's verdict is now judged by its treatments: it is a `violation` only when a treatment failed with every fault fired. A candidate whose only Failed arm is a control, or whose failing treatment missed a fault, is `incomplete`. The explorations of deterministic agents do not change.
- `report` and `compare` remove a stale `pool.json` from their output folder, as they already removed a stale `comparison.json`; `pool` refuses a folder that holds `run.json` rather than deleting it.
- An arm supplies at most 256 metrics, like its 256 operations and child tasks; more ends the arm as Infrastructure Error in both SDKs, and readers and `spec/run.schema.json` reject a row with more. Without a bound, a record could outgrow what the readers accept.
- Python writes `run.json` and the data in `report.html` without indentation, as .NET already did. Records are otherwise unchanged; whitespace carries no meaning in the contract.
- A `replace` replacement function that throws now ends the arm as Infrastructure Error in C#, as it does in Python, even if the scenario catches the exception. Before, C# `trial.ReadAsync(name, read, replacement)` let the exception escape without recording a defect, so a framework that turned it into a tool error could hide it.
- The HTML report follows the [Fluent 2 design system](https://fluent2.microsoft.design/). Its colors, corner radii and shadows are the values of the Fluent web light and dark themes, its text sizes follow the Fluent type ramp, and its tables, badges, message bars, drop-down lists and buttons follow the Fluent UI components. The icons are inline SVG, so the report still loads nothing from the network, and its Content Security Policy still blocks every outside resource.
- Message bars are colored by severity: check violations and regressions are errors; excluded treatments, comparison cautions and comparisons in which one side has no evaluable treatment are warnings; an improvement is a success only when the later run has no Failed row, and is otherwise informational.
- Adding `?theme=light` or `?theme=dark` to the report's URL picks the theme; without it, the report follows the browser's color scheme. This replaces the undocumented `?scoutTheme=` parameter.
- Reports written earlier keep their old design. `perturb report RECORD` writes a record's report again with the current template.

### Fixed

- Timeline markers in the report were drawn half outside their event's box, and the browser clipped them at the box's edge. Each event now draws its marker and its section of the connecting line inside its own box.
- Python could write a record that no reader accepted: with long labels and traces near the event cap, its indented `run.json` passed the 96 MiB limit (110 MB in one test).
- The Python reader allocated the whole 96 MiB limit for every record it read, however small; it now reads in chunks.
- The Python reader's pre-decoding structure check rejected some valid records with long traces: it did not allow for more than about 120 metrics per arm or for braces, brackets and commas in manifest values.

## 1.0.0 — 2026-12-25

First stable release of the contract and both SDKs. Built and verified on Windows 11 and Ubuntu 24.04; not published to a package registry.

### Added

- Contract `perturb.dev/v1`: a per-arm `deadline_ms` that ends a hung arm as Aborted, a provenance `manifest` in every record, and custom fault kinds registered by the host. See [ADR 0005](docs/adr/0005-contract-v1.md).
- Comparison statistics: `perturb compare` and `report` write `comparison.json` with the change in treatment failure rate and its Newcombe 95% interval.
- Python adapters: `PerturbMiddleware` for Microsoft Agent Framework tools, `FaultTransport` for httpx-based model clients, and a pytest plugin (`perturb_report` fixture, `--perturb-out`).
- .NET adapters: `FaultHttpHandler` in `Perturb`, and the new `Perturb.Extensions.AI` package for `AIFunction` tools run by `FunctionInvokingChatClient`, including Agent Framework `ChatClientAgent`.
- Event kind `note` (v1): a diagnostic that rules and checks ignore. `error_note` / `errorNote` on both HTTP adapters records real provider errors as notes, so a report separates the provider's own 429s and timeouts from injected ones without the observation changing a verdict. Added after live runs showed real rate limits changing outcomes.
- Check kind `evaluator` (v1): `{"kind": "evaluator", "name": ...}` declares a host evaluator in the definition. Hosts register evaluators by name, and an undeclared or unregistered evaluator fails before any trial runs.
- CLI exit codes: 0 passed, 1 a check was violated, 2 invalid input, 3 incomplete evidence (Aborted, Infrastructure Error, Not Exercised, Inconclusive or cancelled). JUnit marks only Failed arms as failures and every other non-passing arm as an error.
- CLI `--stop-file PATH` and a cooperative first Ctrl+C, both ending the run with an Aborted arm and a written record. `--dry-run` prints the resolved plan for review.
- CLI output explains every non-passing arm, for example `check-1 (max refunds 1, observed 2)`.
- `planned` and `suppressed` in `stats.json`; `method` and `warnings` (`stopped_early`, `attrition`) in `comparison.json`.
- The exception behind an Infrastructure Error or an unhandled fault stays in memory on each row (`Trial.error`, `Result.Error`) and appears in `assert_passed` / `AssertPassed` messages. Records never contain it.
- C# `Reports.Write(after, directory, before)` writes the same report files as Python's `report`, and `Reports.Explain(row, run)` gives the CLI's one-line explanation. `run.ExitCode` and `exit_code(run)` compute the CLI exit code for SDK runs.
- Reference LLM refund agents in both languages ([`integrations/agents`](integrations/agents)), run offline with a scripted model and live against Azure OpenAI with Microsoft Entra ID. A `guarded` variant pairs the fixed prompt with the non-idempotent tool, so a live run measures the model rather than the tool design. `live.py` runs the live batch from a worktree of the recorded commit, and `table.py` renders the documents' live results table from the records and checks it in the qualification gates.
- A complete own-agent example in both languages ([`samples/first_agent.py`](samples/first_agent.py), [`samples/first-agent`](samples/first-agent)). The release gates run both against the built packages, require identical output, and fail if the README's copy drifts from the file.
- A C# twin of the agent overhead benchmark ([`benchmarks/AgentOverhead`](benchmarks/AgentOverhead)), so adapter cost on a real Agent Framework turn is measured in both languages. The qualification gates build both .NET benchmarks. Both pair benchmarks also report the cost per pair in 100-trial runs, where a run's fixed setup is shared.
- `ExperimentStopped` (Python) and `ExperimentStoppedException` (.NET), which frameworks cannot turn into an ordinary tool error.
- `fingerprint` / `Experiment.Fingerprint` to identify a prompt in the manifest without storing it.
- Compatibility corpus of 0.1.0 definitions and records, read by both test suites.
- `scripts/qualify.py`, one gate runner for every CI system and operating system, and a workflow for self-hosted runners. It also rejects duplicate keys in workflow YAML and installs the build backend from hash-locked requirements.
- Architecture fitness rules: a Python subpackage other than `adapters` needs a declared rule, and the .NET core namespace may not name its in-assembly adapters, which may use only the BCL and the core.
- MIT license ([ADR 0004](docs/adr/0004-license.md)) and third-party notices.

### Changed

- Readers accept `perturb.dev/v1alpha1` and `perturb.dev/v1`; writers emit v1. A legacy record keeps its version when written back.
- Run equality ignores the manifest, so Python and .NET records with the same evidence compare equal.
- When an arm is both stopped and has unfinished children, Aborted takes precedence.
- Report column headings no longer break inside words. The report shows notes, labels missing evidence as such, and states the comparison's warnings and its independence assumption.
- Evaluators are no longer an unnamed list appended after the checks: Python `run(evaluators=...)` takes a mapping and C# `Runner(..., evaluators: ...)` a dictionary, keyed by the names the definition's evaluator checks use.
- Host and adapter defects latch: an unregistered operation, a wrong capability, a nested operation, a missing write receipt, or a custom fault handler that raises ends the arm as Infrastructure Error even if a framework catches the exception. Error messages name the operation and the fix.
- The deadline also covers joining the scenario's managed children (and disposing the scenario in .NET), so a child that ignores cancellation cannot hang a run. Cancelling the caller's token also cancels spawned children.
- In .NET, an `OperationCanceledException` that escapes the scenario without the caller's token being cancelled ends the arm as Infrastructure Error instead of cancelling the whole run.
- `delay` accepts up to 60,000 ms in v1, shorter than the deadline; v1alpha1 keeps its 1,000 ms limit.
- The manifest refuses keys and values that look like credentials.
- A report replaces each output file whole and removes a stale `comparison.json`.
- The Python package's classifiers name Windows and Linux, the systems the release gates ran on, instead of "OS Independent".
- The pytest plugin's output folder name ends with a digest of the test id, so long test ids cannot collide.

### Fixed

- A legacy definition with a non-default deadline or a custom fault kind can no longer be written in the legacy form, which would have silently changed the design. Legacy definitions with custom kinds or evaluator checks are rejected on load.
- Replay rejects a record that omits a selected injection, including a selected `response_loss` after its commit.
- Comparing two records with different executable definitions fails in the library, not only in the CLI.
- The C# reference host fetched a new Entra ID token through the Azure CLI for every model request, which made its live runs about four times slower than Python's. It now reuses a token until shortly before expiry, as the Python host already did. Both hosts now exit with the CLI's exit codes.
- The package consumer test maps vendor packages to the machine's own NuGet sources instead of hard-coding nuget.org, so it runs behind a package mirror.
- The Python record reader rejects input with more JSON entries than any valid record before decoding it, so a small crafted file cannot use gigabytes of memory.
- The .NET SDK serialized definitions, records, statistics and reports through reflection, so it threw `InvalidOperationException` in apps that turn reflection-based serialization off, as trimmed and Native AOT apps do. It now uses generated serialization contracts, the `Perturb` package is marked AOT-compatible so the build checks this, and both .NET test suites run with reflection-based serialization off.
- Each .NET arm waited for a thread-pool hop after cancelling its deadline timer. Cancelling it synchronously cut the median cost of a one-trial pair in the benchmark from about 135 µs to about 87 µs.

See [known limitations](docs/known-limitations.md) and the [migration guide](docs/compatibility.md#migrating-from-010).

## 0.1.0 — local evaluation build, 2026-12-25

Not published. No prior stable version.

- Added independent Python and C# runtimes, CLIs, declarative `perturb.dev/v1alpha1` JSON contracts, paired controls and treatments, typed commit receipts and explicit non-pass outcomes.
- Added business and temporal checks, bounded operation scheduling, host-bound interventions and evaluators, offline reports, record validation, replay and comparison.
- Demonstrated refund reconciliation, conflicting policy evidence, approval invalidation and stale delegation. Added local Agent Framework and MCP execution with a scripted model transport and telemetry checks.
- Added native and cross-language verification, package consumer tests, mutation gates, CI definitions and performance measurements.
- Corrected pre-commit retry, stale approval, false settlement, impossible injection replay, mistyped built-in variants and misleading uncertainty estimates during qualification.

See [open limitations](docs/known-limitations.md) and [upgrade policy](docs/compatibility.md) before adoption.
