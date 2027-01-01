# 0057 - A host command line, a gate action and a scaffold

**Accepted.** A team runs its attach harness from its own small program,
which hands the harness to `perturb.host.main` or `PerturbHost.RunAsync`
and gets the commands `capabilities`, `explore`, `accept`, `gate` and
`reproduce` with the command line's grammar and exit codes. A composite
action gates a pull request with that program, and `perturb init --agent`
writes a toy agent with its host to start from
([#73](https://github.com/yoichiozaki/perturb/issues/73)).

## Context

- The attach harness ([ADR 0037](0037-attach-an-existing-agent.md),
  [ADR 0056](0056-harness-cases.md)) is an API. A team that wanted to search
  its agent in CI wrote its own argument handling, output folders, exit codes
  and comparison with an earlier search, and each team wrote them
  differently. The reference hosts in `integrations/agents` each have their
  own.
- `perturb explore` runs only the built-in simulations, and must keep doing
  so: the command line loads no code that a definition names
  ([ADR 0003](0003-local-safety.md)).
- A search can take longer than a CI job allows. The harness had no way to
  stop a search from outside or to bound it in time, so a job that hit its
  limit lost the search.
- `compare-search` gates a search against a baseline
  ([ADR 0039](0039-search-comparison.md)), but the baseline had to be one
  search, and a harness of cases writes one search per case.

## Decision

- **Host.** `main(factory, variants=...)` (`PerturbHost.RunAsync(args,
  factory, variants)`) reads the arguments, builds the harness of the chosen
  `--variant` with the team's `factory` and runs the command. The variants
  are labels, the first the default. Nothing is loaded by name: the program
  imports its own harness. The grammar is the command line's
  ([ADR 0046](0046-one-command-line.md)), its usage errors name the parser
  `perturb-host`, and so are the exit codes: 0 passed, 1 a violation or a new
  finding, 2 invalid input, 3 incomplete. `conformance/host.json` holds the
  argument vectors that both suites read.
- **Commands.** `capabilities` prints the harness's report. `explore`
  searches every case, or each `--case`, and writes one folder per case.
  `accept --baseline DIR` searches and writes the search as the baseline,
  findings included, so the gate fails only on a new one; it refuses an
  incomplete search and writes nothing, exiting 1 when a control failed and
  3 otherwise. `gate --baseline DIR` checks that the baseline holds one folder
  per case and no evidence of its own, and refuses a case the harness does
  not state; it claims its folders, searches, writes `OUT/search/<case>` and
  `OUT/changes/<case>` with `changes.json`, `changes.xml` and
  `changes.html`, prints each case's comparison lines and exits by the worst
  verdict. `reproduce finding.json` runs a finding with its case's prompt,
  mapping `<case>-finding-N` to its case, and reads at most 64 KiB as the
  command line reads a definition.
- **Time and progress.** `explore` gains `cases`, `stop`, `minutes` (above 0
  and at most 1,440), `manifest` and `progress`. A stop or the time budget
  ends the search cooperatively at the next operation, incomplete; when it
  ends a control, the summary says the search was stopped, not that the agent
  failed. The core `explore` calls `progress` with the number of candidates
  recorded. The host prints a line every ten candidates on standard error
  with the time left, and the first Ctrl+C stops the search cooperatively.
- **Job summary.** When `GITHUB_STEP_SUMMARY` is set, `gate` appends its
  comparison lines under `## Perturb gate: <harness> <variant>: <verdict>`.
- **Action.** `.github/actions/gate/action.yml` runs `<command> gate
  --baseline DIR --out DIR [--variant V]`, uploads the output folder even
  when the gate fails, and fails the step with the gate's code, which it also
  returns as `code`. Inputs reach the script through the environment, and
  every action it uses is pinned to a commit; `scripts/workflows.py` refuses
  an unpinned `uses` in any workflow or action. The `checks` job of this
  repository uses it on a scaffolded host: the main variant passes and the
  broken one fails the step with code 1.
- **Scaffold.** `perturb init --agent NAME` writes a toy refund agent with
  one invariant and one goal, and the host that runs it, with the variants
  `main` and `broken`. Python offers `plain`, `agent-framework`,
  `openai-agents` and `langgraph`, and writes `toy_agent.py` and
  `perturb_host.py`; C# offers `plain` and `extensions-ai`, and writes
  `PerturbHost.csproj`, `Program.cs` and `ToyAgent.cs`, which pin the SDK's
  own version. Neither overwrites a file, and C# refuses a folder that holds
  any `.cs` or `.csproj`, which its project would compile. TypeScript's
  scaffold is in the [amendment](#amendment-the-typescript-scaffold-89).

## Consequences

- `conformance/install.py` runs the plain scaffold from the installed wheel
  and NuGet package in a clean folder: `accept` and `gate` exit 0, the
  broken variant's gate exits 1 with one new finding and one failed testcase
  in `changes.xml`, the finding reproduces, and the Python and C# hosts print
  the same bytes for every command. It also builds and gates the C#
  `extensions-ai` scaffold against the packaged adapter.
  `conformance/adapters.py` writes each Python framework's scaffold in that
  framework's locked environment, type-checks it with `mypy --strict` and
  runs `accept`, `gate` and the broken gate.
- `perturb explore` still refuses a definition whose target is not built in;
  a test in each suite holds it.
- C# `Harness.ExploreAsync` keeps its 1.x signature as an overload, so a
  caller that passes the token by position still compiles and binds.
  `Runner.ExploreAsync` gains a trailing optional `progress`, which is source
  compatible and changes its binary signature, as `manifest` and `alone` did.
  C# `Harness.MaxMinutes` (Python `perturb.harness.MAX_MINUTES`) states the
  longest time budget.
- The TypeScript host came with the TypeScript attach harness
  ([ADR 0087](0087-typescript-attach-harness.md)).
- The reference hosts in `integrations/agents` keep their own command lines.
  They run the shared experiment files on many frameworks and compare the
  records across hosts, with options such as `--sessions` that no harness
  has; the host is for a team's harness, which those hosts do not use.

## Alternatives considered

- **`perturb host module:factory`.** A command that imports the team's
  module by name would load code that no host registered, which ADR 0003
  refuses, and would need the team's dependencies in the command line's
  environment.
- **A baseline of one search.** The gate would compare only one case, and a
  harness of cases would need one baseline folder and one gate step per
  case.
- **Overwrite the baseline on `gate`.** A gate that also accepts lets a
  regression into the baseline unreviewed; `accept` is a separate command
  whose output a reviewer sees in the pull request.
- **Stop with an exception.** A search that raised on its time budget would
  write nothing; a cooperative stop writes an incomplete search whose
  findings are still evidence.

## Amendment: the TypeScript scaffold (#89)

The TypeScript command line has `init --agent` too
([#89](https://github.com/yoichiozaki/perturb/issues/89)). It writes
`toy-agent.mts` and `perturb-host.mts` and refuses, before it writes either,
when one exists.

- **Agents.** `plain` is the Python and C# agent of that name. `openai` is a
  tool loop on the official OpenAI SDK, `openai-agents` is an agent of the
  OpenAI Agents SDK, and `ai-sdk` is one of the Vercel AI SDK on its OpenAI
  provider. `langgraph` is Python's agent of that name on LangGraph.js, with
  LangChain's OpenAI chat model, and switches LangSmith tracing off like it.
  These are the agents whose model and tools the TypeScript harness wires on a
  real SDK in its tests.
- **Two files that run as they are.** Node.js strips the types from 22.18, so
  the scaffold needs no build and no `tsconfig.json`. It uses only syntax that
  can be stripped.
- **`.mts`, not `.ts`.** `perturb-agents` is an ES module. Node.js reads a
  `.ts` file as the nearest `package.json` says, and npm 12 writes
  `"type": "commonjs"`, under which the import fails. An `.mts` file is an ES
  module everywhere.
- **The SDK is the team's to install.** The header of each file names its
  packages. The command line installs nothing and adds no dependency.

Consequences:

- `typescript/test/scaffold.test.ts` type-checks each scaffold strictly against
  the real SDKs, and runs `capabilities`, `accept`, `gate`, the broken gate and
  `reproduce`. `conformance/install.py` runs them all from the packed tarball,
  with the SDKs linked into a consumer that has no registry, and requires the
  plain host of every language to print the same bytes for every command.
- Writing the `openai-agents` agent showed that a spread of a wired tool lost
  its function ([ADR 0077](0077-typescript-tools.md)). It no longer does.
