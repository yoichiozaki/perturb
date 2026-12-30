---
title: Get started
---
# Get started

Test a refund agent that retries after losing a reply. The first write already succeeded. A safe agent checks the status before acting again. This experiment uses a simulated payment ledger and a scripted workflow: no API key, model call or real money.

## Get the source

```sh
git clone https://github.com/yoichiozaki/perturb.git
cd perturb
```

Use **one** of the native SDKs below. Build from this checkout, not from a public package registry. These commands use a POSIX shell. On Windows, follow the [PowerShell quickstart](../../../README.md#five-minute-experiment-no-api-key).

## Python 3.11+

```sh
python3 -m venv .quick
.quick/bin/python -m pip install ./python
cli=.quick/bin/perturb
```

## C# with .NET 10

```sh
dotnet pack dotnet/Perturb.Cli -c Release -o dist
dotnet tool install Perturb.Cli --version 1.19.0 --source ./dist --tool-path ./local-tools
cli=./local-tools/perturb
```

## TypeScript on Node.js 22+ (preview)

```sh
npm ci --prefix typescript --ignore-scripts
npm run --prefix typescript build
npm pack ./typescript --pack-destination dist --ignore-scripts
npm install --prefix ./local-npm --offline --ignore-scripts ./dist/perturb-agents-1.19.0-preview.tgz
cli=./local-npm/node_modules/.bin/perturb
```

The [TypeScript engine](../../../typescript/README.md) writes the same records as the other two, has no runtime dependency and installs without the network.

## Reproduce the failure

All three CLIs read the same [experiment definition](../../../experiments/refund.json). Run these commands from the repository root, using fresh output directories.

```sh
"$cli" run experiments/refund.json --variant broken --out before
```

**Expect exit code 1.** The healthy control records one refund. In each of three treatments, the first refund commits, its reply is lost and a blind retry produces a second refund. The maximum of one is violated.

## Verify the fix

```sh
"$cli" run experiments/refund.json --variant fixed --out after
"$cli" compare before/run.json after/run.json --out comparison
```

**Expect exit code 0 from the fixed run.** Open `comparison/report.html`. Reconciliation finds the committed payment and avoids a second write. Both a minimum and a maximum matter: doing nothing would also be wrong.

![Comparison report showing three failed treatments before the fix and none afterwards](../../../docs/refund.png)

## Next steps

- [Connect your workflow](../../../docs/api.md) and check an independent state probe.
- [Choose an integration](../../../docs/integrations.md) and check which paths were exercised offline or live.
- [Explore faults](../../../docs/guide/explore.md) and replay a counterexample.
- [Understand the limits](../../../docs/known-limitations.md). Three deterministic trials are not a production failure rate.
