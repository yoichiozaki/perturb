# Development and verification

Use Python 3.12 for contributor checks and a .NET SDK capable of targeting .NET 10, with the .NET 10 runtime. Consumer installations need only their own runtime. Use a short checkout path on Windows. Do not run Python with assertions disabled.

## One command

`scripts/qualify.py` runs every gate in order and stops at the first failure. CI on every system runs exactly this script, so a green local run predicts a green CI run on the same OS. Run it from a virtual environment, because it installs the locked development tools into the active interpreter:

```powershell
python -m venv .venv
.\.venv\Scripts\python scripts\qualify.py
```

It takes about 8 minutes on a warm cache and needs package feed access for the locked dependencies. It ends with `All qualification gates passed in N s`.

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
& $py conformance\fitness.py
& $py conformance\generate.py --check --oracle-only
& $py conformance\generate.py --sweep 10000
& $py conformance\compare.py
& $py conformance\mutations.py
```

`fitness.py` checks dependency direction (no vendor imports in either core, each adapter limited to its own vendor) and compares the public API of both SDKs and all adapters with `conformance/api.json`.

The reference interpreter, `conformance/oracle.py`, computes from the contract's [numbered rules](spec/contract.md#numbered-rules) the record each run must write, without either SDK ([ADR 0029](docs/adr/0029-reference-interpreter.md)). When you change a numbered rule, change the contract, the interpreter and its mutant for that rule together, then run `python conformance/generate.py` to rewrite `conformance/oracle.json` and review its difference like a golden file: a changed `expected` record is a change of meaning for both SDKs. `--check` also runs both SDKs' oracle tests; `--sweep N` runs them on N more sampled cases written to `artifacts/`. `python conformance/mutations.py --shared` applies each wrong rule of its `SHARED` list to both SDKs at once and reports which ones `compare.py` misses; it took 77 minutes on Windows and is a measurement, not a gate.

The differential gate uses the Release CLI, validates JSON Schemas, compares exact decoded evidence, checks the refund golden sequence, JUnit and derived statistics, and replays each runtime's records on the other. A broken variant is **expected** to fail. The harness verifies that failure and returns success only when the expected counterexample and correction are both observed. Mutation checks change disposable copies; a compile error is not a killed mutation.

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
& $py conformance\install.py
& $py conformance\adapters.py
```

`install.py` installs the built packages into a new virtual environment, a private tool path and a fresh NuGet cache, then runs the quickstart and a packaged adapter consumer. `adapters.py` creates hash-locked environments for the agent stack, type-checks and tests the adapters in both languages, and checks that the Python and C# reference agents produce identical records with the scripted model; see [integrations](docs/integrations.md). Reproduce [performance](docs/measurement.md) on an otherwise idle machine. Use `& $py conformance\repeat.py --seconds 180` for a bounded repeat check. Never run concurrent harnesses against the same output directory.

## Continuous integration

`.github/workflows/ci.yml` defines the hosted matrix: `scripts/qualify.py` on Windows, Linux and macOS, and the core tests on Python 3.11 and 3.13. Its jobs run only when the repository variable `PERTURB_HOSTED_CI` is `true`, so forks and private copies spend no runner minutes unless they opt in. This repository has opted in: pushes to `main` run all three systems, and pull requests run Windows and Linux, because macOS minutes cost the most. `.github/workflows/self-hosted.yml` runs the same script, and the core tests on Python 3.11 and 3.13, on self-hosted runners labelled `perturb`. It has a manual trigger only, so a push cannot run code on those machines. `azure-pipelines.yml` defines the same gates for Azure DevOps and has not been run.

## Change checklist

- Review the [contract](spec/contract.md), [domain model](docs/architecture/domain.md) and [compatibility policy](docs/compatibility.md). State the failure you can falsify. Include a missed-injection or missing-evidence case where relevant.
- Review an API change in both languages. Only after approval, run `python conformance/fitness.py --snapshot`, inspect the exact diff and rerun without the flag. Avoid snapshot churn due to interpreter or SDK changes.
- A report script or style change requires updating its CSP digest, verifying both embedded copies, opening a generated offline comparison in the light and dark themes (`?theme=light` and `?theme=dark` at the end of the URL) and checking the timeline filters. Use the Fluent token variables already defined in the template for colors; take any new token's value from the package named in the template's header. Keep the two checked-in screenshots, `docs/refund.png` and `docs/refund-timeline.png`, current.
- Update the change log, decision records, adoption evidence and next release gate. Never attach private traces. Use [private reporting](SECURITY.md) for security concerns.
