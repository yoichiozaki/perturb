# Development and verification

Use Python 3.12 for contributor checks, a .NET SDK capable of targeting .NET 10, with the .NET 10 runtime, and Node.js 22 or later with npm for the TypeScript engine. Consumer installations need only their own runtime. Use a short checkout path on Windows. Do not run Python with assertions disabled.

## One command

`scripts/qualify.py` runs every gate in order and stops at the first failure. CI runs the same gates through this script, split into jobs, so a green full run predicts a green CI run on the same OS.

On a workstation, run the light gates and let the hosted CI run the rest. Run them from a virtual environment, because the script installs the locked development tools into the active interpreter:

```powershell
python -m venv .venv
.\.venv\Scripts\python scripts\qualify.py --quick
.\.venv\Scripts\python scripts\cloud.py
```

`--quick` runs the setup gates, `scripts/workflows.py`, lint, formatting, type checks, the three SDKs' unit tests, `conformance/fitness.py`, the reference interpreter's check and the live tables' check. It took 64 seconds on an i7-12700K workstation, 4 of them for the TypeScript engine's install, build and tests. It skips the oracle sweep, the soak and size checks, the benchmark builds, the packages and their installation, `compare.py`, the mutation gates and the framework hosts.

`scripts/cloud.py` runs the full qualification on the hosted CI for HEAD and waits for it. It needs a clean tree and an authenticated `gh`, because the run checks the commit, not the working copy. It follows HEAD's newest run of the workflow if there is one (`--new` starts another), or pushes HEAD without forcing to the current branch and follows the run of its open pull request. Otherwise it starts a manual run on that branch, or on `cloud/<commit>` when HEAD is on `main` or detached. A manual run covers Windows and Linux, and macOS with `--macos`. The script prints each job as it finishes and the end of each failed job's log. It runs jobs that failed only because no runner took them again, up to twice. It then waits for the commit's runs of the other workflows, such as the website build that a push to `main` starts, and exits 0 only when every job and those runs passed. `--run ID` follows a given run.

Before a release, `python scripts/cloud.py --receipt` starts nothing and prints HEAD's release receipt ([ADR 0049](docs/adr/0049-release-hygiene.md)). It reads the plan from `ci.yml` at a clean HEAD: the mutation jobs on Linux, the other jobs on Windows and Linux, the macOS groups, the `hosts` and version jobs. It then shows, for the given run (`--run ID`) or for each run of HEAD, newest first, the scope and the planned and shown jobs. It also shows each system's runner image and its CPython, .NET SDK and Node.js versions, as the logs of the checks jobs and the version jobs state them. It exits 0 at the first full run whose every planned job passed. It refuses a run that is documentation only, unfinished, cancelled or skipped, or that lacks macOS, and any job that is missing, unplanned or not passed. `scripts/receipts.json` holds saved runs on which `scripts/workflows.py` checks that decision.

The full run, without arguments, took 48 minutes on the same workstation with every core busy, most of it in mutation testing. Keep it for a dedicated machine, never one that other work shares, and use the hosted CI otherwise. It needs package feed access for the locked dependencies, prints each gate's duration and the slowest gates, and ends with `All qualification gates passed in N s`.

`--job NAME` runs one of the jobs that CI runs side by side: `mutations-typescript-1` to `-4`, `mutations-dotnet-1` to `-6`, `mutations-python-1` to `-4`, `adapter-hosts-1` and `-2`, `adapter-mutations`, `compare`, `checks` and `adapter-tests`, longest first. Each job first runs the setup gates and builds what its own gates need; together they run every gate once, which `scripts/workflows.py` checks; the CI matrix takes its jobs from `scripts/scope.py`, whose full set must be exactly these jobs. The two `adapter-hosts` jobs each run half of the agent host runs (`conformance/adapters.py --part hosts --shard K/2`) and check each run; once every job has passed, CI's `hosts` job runs `--gather` on Windows and on Linux, which checks what all their records show together and requires each run exactly once, from this commit. To reproduce `--gather`, run both shards in one clone first.

To reproduce one CI job, run it in a fresh clone. On macOS CI runs the same jobs as `qualify.py`'s five `GROUPS`, each on one runner, one job after another: `adapter-hosts-tests-dotnet-9-10-python-7-8-checks`, which also runs `--gather` after the second shard; `mutations-dotnet-1-2-typescript-1-2-python-1-2` and the same for shards 3 and 4 and for 5 and 6; and `adapter-mutations-dotnet-7-8-typescript-7-8-compare`, which runs `compare`, `mutations-dotnet-7` and `-8`, `mutations-typescript-7` and `-8` and `adapter-mutations`; `--job` runs a group too. A macOS group has 240 minutes, a Windows or Linux job 45. An account runs at most five macOS jobs at once, shared with its other repositories, and GitHub cancels a macOS job that no runner took for 15 to 35 minutes. `PERTURB_JOBS=N` lets each mutation gate run N scratch trees at once (default 1). With `--job`, unless `PERTURB_JOBS` is set, a job uses 4 for the Python mutations, 3 for the adapters' mutation controls and 2 elsewhere; set `PERTURB_JOBS=1` on a machine that other work shares.

## Individual gates

The script runs the following, which you can also run one by one. The PowerShell commands assume the repository root.

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --require-hashes -r python\dev.lock
& $py -m pip install --no-deps -e python
& $py -m ruff check --config python\pyproject.toml python\perturb python\tests conformance samples integrations benchmarks scripts
& $py -m ruff format --check --config python\pyproject.toml python\perturb python\tests conformance samples integrations benchmarks scripts
& $py -m mypy --config-file python\pyproject.toml python\perturb --exclude 'adapters[\\/]agent_framework\.py$'
& $py -m pytest -q python\tests
$projects = "Perturb", "Perturb.Cli", "Perturb.Tests", "Perturb.Extensions.AI", "Perturb.Extensions.AI.Tests"
foreach ($project in $projects) { dotnet restore dotnet\$project --locked-mode }
dotnet test dotnet\Perturb.Tests -c Release --no-restore
foreach ($project in $projects) { dotnet format dotnet\$project\$project.csproj whitespace --verify-no-changes --no-restore }
npm ci --prefix typescript --ignore-scripts --no-audit --no-fund
npm run --prefix typescript build
npm test --prefix typescript
& $py conformance\fitness.py
& $py conformance\generate.py --check --oracle-only
& $py conformance\generate.py --search --check  # search vectors alone
& $py conformance\generate.py --sweep 10000
& $py conformance\readers.py                   # --seed N, --count N
& $py conformance\compare.py
& $py conformance\mutations.py                 # --part python|dotnet, --shard K/N, --jobs N
```

`fitness.py` checks dependency direction (no vendor imports in either core, each adapter limited to its own vendor and its runtime's internal wire module, [ADR 0051](docs/adr/0051-one-wire-module-per-runtime.md)) and compares the public API of both SDKs and all adapters with `conformance/api.json`. For the TypeScript engine ([ADR 0038](docs/adr/0038-typescript-engine.md)) it requires a private package with no runtime dependency, exactly the pinned compiler and Node.js types, a lock file of registry packages with integrity hashes and no install scripts, imports only of Node.js built-ins and the layers below (model, engine, reader), and compares the compiled declarations of every export with the snapshot, so run it after the TypeScript build.

The reference interpreter, `conformance/oracle.py`, computes from the contract's [numbered rules](spec/contract.md#numbered-rules) the record each run must write, without either SDK ([ADR 0029](docs/adr/0029-reference-interpreter.md)). When you change a numbered rule, change the contract, the interpreter and its mutant for that rule together, then run `python conformance/generate.py` to rewrite `conformance/oracle.json` and review its difference like a golden file: a changed `expected` record is a change of meaning for both SDKs. `--check` also runs the three SDKs' oracle tests; `--sweep N` runs them on N more sampled cases written to `artifacts/`. `conformance/readers.py` edits the records, searches and definitions that the Python command line writes at random from a seed, and requires every reader of the three command lines to decide each edited file alike: the same exit code, one `perturb: ` line and nothing else on a refusal, and otherwise the same output apart from the manifest. It keeps the inputs of any disagreement in `artifacts/readers`; `--seed` reproduces them. `python conformance/mutations.py --shared` applies each wrong rule of its `SHARED` list to both SDKs at once and reports which ones `compare.py` misses; it took 77 minutes on Windows and is a measurement, not a gate.

For `R-SEARCH`, change [`conformance/search_oracle.py`](conformance/search_oracle.py) and its per-rule mutants ([ADR 0090](docs/adr/0090-reference-rules-search.md)). `python conformance/generate.py --search` rewrites only [`search-oracle.json`](conformance/search-oracle.json). Review the expected searches and forgeries like the run records. `--search --check` checks this file alone; `--check --oracle-only` checks both files and `--check` also runs both suites in all three SDKs. `--sweep` samples runs, not searches. `python conformance/mutations.py --common-mode` is a hosted gate: the ordinary comparison must stay green while the named oracle cases fail in all three SDKs.

The differential gate uses the Release CLI, validates JSON Schemas, compares exact decoded evidence, checks the refund golden sequence, JUnit and derived statistics, and replays each runtime's records on the other. A broken variant is **expected** to fail. The harness verifies that failure and returns success only when the expected counterexample and correction are both observed. Mutation checks change disposable copies; a compile error is not a killed mutation. A mutation of a core counts only when a test fails on it: in Python on an assertion, in C# with a failed test among as many as the unchanged tree runs, in TypeScript with a failing test after a clean build. The log names the tests that caught each mutation, and `artifacts/mutations/<runtime>-<K>of<N>.json` lists them for each shard; any other outcome fails the gate under its own name: survived, compile error, crash, missing tests or no tests. Each worker of a mutation gate builds its own copy and checks that its tests pass unchanged before it takes a mutation. A Python mutation runs its tests with `-x` first and again in full unless that run already shows the required failure, so the verdict is always the full run's. A C# mutation likewise runs its tests first with xUnit's `StopOnFail`; that run decides it only with exit 1 and failed tests that each passed on the unchanged tree, and any other end is repeated in full and judged as above.

## Website

The [Pages site](https://yoichiozaki.github.io/perturb/) builds from the repository root using Hugo 0.173.1. Edit the original Markdown in `docs`, `spec/contract.md` or the mounted root files, not the generated HTML. `hugo.toml` selects the inputs; `site` contains the layouts, assets and quickstart. Run `hugo server` and follow its project URL, including `/perturb/`.

To reproduce the Pages gate, use a fresh output directory:

```powershell
$output = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
hugo --panicOnWarning --destination $output
python site\check.py $output
```

The Pages workflow builds and checks links on pull requests and pushes to `main`. Only `main` can deploy, including a manual dispatch from that branch. Use **GitHub Actions** as the Pages source. Generated files do not belong in the source branch.

## Packaging and integration

Use a clean `dist` directory for each version. Restore needs access to the package feeds or a populated cache. No command publishes.

```powershell
& $py -m build --wheel --outdir dist python
dotnet pack dotnet\Perturb -c Release --no-build -o dist
dotnet pack dotnet\Perturb.Cli -c Release --no-build -o dist
dotnet pack dotnet\Perturb.Extensions.AI -c Release --no-restore -o dist
npm pack ./typescript --pack-destination dist --ignore-scripts
& $py conformance\install.py
& $py conformance\adapters.py
```

`install.py` installs the built packages into a new virtual environment, a private tool path, a fresh NuGet cache and an empty npm project with no registry, then runs the quickstart in each and a packaged adapter consumer. `npm pack` needs the TypeScript build (`npm run --prefix typescript build`); `install.py --runtime typescript` tests the npm package alone. `adapters.py` creates hash-locked environments for the agent stack, type-checks and tests the adapters in both languages, requires the same files from the three copies of reference applications A and D, and checks that the reference agents of the three languages produce identical records with the scripted model; see [integrations](docs/integrations.md). Reproduce [performance](docs/measurement.md) on an otherwise idle machine. Use `& $py conformance\repeat.py --seconds 180` for a bounded repeat check. Never run concurrent harnesses against the same output directory.

## Continuous integration

`.github/workflows/ci.yml` defines the hosted matrix: the thirty-two jobs of `scripts/qualify.py` on Linux, the five of them that do not run mutation controls on Windows and, as two groups, on macOS, a `hosts` job on Windows and on Linux that checks the two `adapter-hosts` shards' records together once every job passed, the core tests on Python 3.11, 3.13, 3.14 and 3.15 (the qualify jobs run 3.12; `scripts/workflows.py` requires these minors to be exactly the classifiers of `python/pyproject.toml`, and the self-hosted loop to run the same), the TypeScript engine's tests on Node.js 24 and 26 (`checks` runs them on Node.js 22, which `setup-node` installs only for the jobs whose names end with `checks` or contain `compare` or `typescript`, the jobs that build the engine, as `scripts/workflows.py` requires), and a `qualified` job, the one status to require. A mutation control asks whether a test catches a wrong rule, which does not depend on the system, and the controls are nine tenths of the work, so one system runs them.

`qualified` waits for every other job and passes only when the scope was read and says full or documentation, `qualify` passed, and `hosts` and the version jobs passed on a full run or were skipped on a documentation run; `scripts/workflows.py` runs its decision on synthetic results of those jobs, and a failed, cancelled or missing one fails it. A first job, `changes`, runs `scripts/scope.py` to choose the jobs and systems. A change set of documentation only (`docs/`, Markdown files at the top level and in `.github/`) runs the `checks` job alone, because it holds every gate that reads documentation, and skips the core tests on other Python and Node.js versions.

A pull request's change set runs from its base, a push's from the last commit on `main` that passed every job. Any other change, a manual run, and a change set it cannot read in full run every job. The jobs cache pip, NuGet and npm downloads; pip still checks every hash, NuGet every lock file and npm every package's integrity. Its jobs run only when the repository variable `PERTURB_HOSTED_CI` is `true`, so forks and private copies spend no runner minutes unless they opt in. This repository has opted in: pushes to `main` run all three systems, pull requests run Windows and Linux, because macOS minutes cost the most, and a manual run adds macOS unless its `macos` input is false. `.github/workflows/self-hosted.yml` runs the whole script in one job per machine, and the core tests on Python 3.11, 3.13, 3.14 and 3.15, on self-hosted runners labelled `perturb`. It has a manual trigger only, so a push cannot run code on those machines. `azure-pipelines.yml` defines the same gates for Azure DevOps and has not been run; it publishes only `artifacts/parity/passing/*.xml`, the JUnit of the runs that must pass, which `compare.py` collects.

## Change checklist

- Review the [contract](spec/contract.md), [domain model](docs/architecture/domain.md) and [compatibility policy](docs/compatibility.md). State the failure you can falsify. Include a missed-injection or missing-evidence case where relevant.
- Review an API change in every language. Only after approval, run `python conformance/fitness.py --snapshot`, inspect the exact diff and rerun without the flag. Avoid snapshot churn due to interpreter or SDK changes.
- A report script or style change requires updating its CSP digest, verifying both embedded copies, opening a generated offline comparison in the light and dark themes (`?theme=light` and `?theme=dark` at the end of the URL) and checking the timeline filters. Use the Fluent token variables already defined in the template for colors; take any new token's value from the package named in the template's header. Keep the two checked-in screenshots, `docs/refund.png` and `docs/refund-timeline.png`, current.
- Update the change log, decision records, adoption evidence and next release gate. When a milestone completes, raise the version in all three runtimes (TypeScript with `-preview`) with a new change log heading; `conformance/fitness.py` requires them to agree. Never attach private traces. Use [private reporting](SECURITY.md) for security concerns.
