# Third-party notices

Perturb's core packages (`perturb-agents` without extras, `Perturb`, `Perturb.Cli`) have no runtime dependencies beyond the Python standard library or the .NET runtime.

A published package pulls in the following only when you choose it. The licenses below come from each package's own metadata for the pinned versions.

| Component | Pulled in by | Version | License |
| --- | --- | --- | --- |
| Microsoft.Extensions.AI (and .Abstractions) | `Perturb.Extensions.AI` | 11.0.1 | MIT |
| agent-framework-core | `perturb-agents[agent-framework]` | >=1.29,<2 (tested 1.29.0) | MIT |
| httpx2 | `perturb-agents[http]` | >=2.18,<3 (tested 2.18.1) | BSD-3-Clause |

The HTML templates in `python/perturb` (`report.html`, `explore.html` and `changes.html`) ship in the wheel and the npm package and are embedded in the `Perturb` assembly, which the `Perturb` and `Perturb.Cli` packages contain. They hold values and icon paths copied from two Microsoft projects; `changes.html` holds only theme values. The packages do not depend on these projects, and a report downloads nothing when it opens.

| Component | Copied into the template | Version | License |
| --- | --- | --- | --- |
| @fluentui/tokens | Web light and dark theme values: colors, font families, corner radii, strokes, shadows and motion | 1.0.0-alpha.25 | MIT |
| Fluent UI System Icons | Eight icon paths: info, warning, error, success, a chevron and three arrows | commit `acc9fdaa` | MIT |

Each template's header comment carries the copyright notices of what it copies and the MIT license text. The reports name the Segoe UI font but do not include it; a browser without the font uses the next font in the template's list.

The integration hosts, tests and benchmarks are not shipped in any package. They also use the following:

| Component | Version | License |
| --- | --- | --- |
| agent-framework-openai | 1.19.1 | MIT |
| mcp, mcp-types (Python) | 2.3.0 | MIT |
| tenacity | 9.1.4 | Apache-2.0 |
| starlette, sse-starlette, uvicorn (with `mcp`) | 1.11.1, 4.0.1, 0.58.0 | BSD-3-Clause |
| ModelContextProtocol.Core (.NET) | 2.4.1 | Apache-2.0 |
| ModelContextProtocol, ModelContextProtocol.AspNetCore (.NET) | 2.4.1 | Apache-2.0 |
| Microsoft.AspNetCore.TestHost | 10.0.16 | MIT |
| openai (Python) | 3.72.0 | Apache-2.0 |
| azure-identity / azure-core (Python) | 1.27.1 / 1.41.0 | MIT |
| pydantic | 2.14.4 | MIT |
| pytest, mypy | 9.2.0, 2.5.0 | MIT |
| Microsoft.Agents.AI, Microsoft.Agents.AI.OpenAI, Microsoft.Agents.AI.Workflows | 1.29.0 | MIT |
| OpenAI (.NET), System.ClientModel | 2.15.0, 1.17.0 (1.16.0 in the Semantic Kernel host) | MIT |
| Azure.Identity (.NET) | 1.21.0 | MIT |
| Microsoft.Extensions.AI.OpenAI | 11.0.1 (10.5.0 in the Semantic Kernel host) | MIT |
| openai-agents | 0.27.0 | MIT |
| langgraph, langgraph-prebuilt | 1.3.4, 1.1.3 | MIT |
| langchain-core, langchain-openai, langsmith | 1.9.5, 1.8.11, 0.18.0 | MIT |
| Microsoft.SemanticKernel.Core, .Abstractions, .Connectors.OpenAI | 1.83.0 | MIT |
| agent-framework-foundry, azure-ai-projects, azure-storage-blob | 2.1.0, 2.12.1, 12.31.1 | MIT |
| aiohttp | 3.14.5 | Apache-2.0 AND MIT |
| httpx | 0.29.0 | BSD-3-Clause |
| a2a-sdk | 1.4.1 | Apache-2.0 |
| agent-framework-a2a | 1.0.0b261215 | MIT |
| google-api-core, google-auth, googleapis-common-protos, proto-plus (with `a2a-sdk`) | 2.46.2, 2.63.7, 1.76.0, 1.29.0 | Apache-2.0 |
| protobuf, httpcore | 7.37.1, 1.0.9 | BSD-3-Clause |
| pyasn1, pyasn1-modules, wrapt | 0.6.5, 0.4.2, 2.5.2 | BSD-2-Clause |
| json-rpc | 1.15.3 | MIT |
| culsans, aiologic | 0.11.0, 0.17.1 | ISC |
| A2A, A2A.AspNetCore (.NET) | 1.0.0-preview4 | Apache-2.0 |
| Microsoft.Agents.AI.A2A | 1.29.0-rc1 | MIT |
| xunit | 2.9.3 | Apache-2.0 |
| Microsoft.NET.Test.Sdk | 17.14.1 | MIT |

The hash-locked files list the full transitive sets: `python/dev.lock`, `integrations/*/requirements.lock` and each project's `packages.lock.json`. Re-check the licenses of the exact versions before each release to PyPI or nuget.org (see `docs/adr/0004-license.md`).
