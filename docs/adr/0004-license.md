# 0004 — License: MIT

**Accepted for 1.0.0.** The repository, the `perturb-agents` wheel and the `Perturb`, `Perturb.Cli` and `Perturb.Extensions.AI` NuGet packages carry the MIT license (`LICENSE`, `python/LICENSE`, `PackageLicenseExpression`). The copyright line is "Perturb contributors".

## Why

An enterprise adopter cannot evaluate a package without a license. Without one, the packages are "all rights reserved" by default, so no one could use them. MIT matches the licenses of the frameworks Perturb integrates with:

| Dependency | Where | License (from package metadata) |
| --- | --- | --- |
| Microsoft.Extensions.AI 11.0.1 | `Perturb.Extensions.AI` runtime | MIT |
| agent-framework-core 1.29.0 | `perturb-agents[agent-framework]` extra | MIT |
| httpx2 2.18.1 | `perturb-agents[http]` extra | BSD-3-Clause |
| openai 3.72.0 (Python) | integration host only | Apache-2.0 |
| OpenAI 2.15.0, Microsoft.Agents.AI 1.29.0, Azure.Identity 1.21.0 (.NET) | integration host only | MIT |

MIT is short and permissive, and it adds no obligations that conflict with these licenses. The core packages have no runtime dependencies. `THIRD-PARTY-NOTICES.md` lists every dependency that a published package can pull in.

## Consequences

Before each release to PyPI or nuget.org, re-check the licenses of the exact dependency versions being shipped and update `THIRD-PARTY-NOTICES.md`.

## Rejected alternatives

- **Apache-2.0.** It includes a patent grant, which some enterprises prefer. It also adds NOTICE-file obligations to every redistributor. Either license would suit the project; MIT is shorter and matches most of the dependencies above.
