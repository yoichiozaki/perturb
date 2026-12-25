# Perturb roadmap

1.0.0 is the first stable contract and SDK release. This roadmap lists what is planned next, in order. Each item names the evidence that closes it, because the release decision depends on evidence, not on the number of adapters. Current state: [development status](docs/development-status.md); open risks: [known limitations](docs/known-limitations.md).

## Before publishing the packages

1. ~~**Run the hosted CI matrix, including macOS.**~~ **Done.** Run 51796762890 on `a624a4a` passed on Windows, Linux and macOS, and all three built the same wheel byte for byte ([development status](docs/development-status.md#verification)).
2. **Choose and reserve the package names, and set up signing and provenance** for PyPI and nuget.org. The Python import name and command, both `perturb`, are also used by an unrelated PyPI project, so installing both would overwrite one with the other. Exit test: reserved names that do not collide, and signed packages whose checksums match the CI run.

## 1.1 — framework breadth

1. ~~**More frameworks, each with a real execution, a negative control and a parity fixture:** LangGraph and the OpenAI Agents SDK in Python, Semantic Kernel in C#.~~ **Done offline.** [`integrations/openai_agents`](integrations/openai_agents), [`integrations/langgraph`](integrations/langgraph) and [`integrations/semantic_kernel`](integrations/semantic_kernel) run the real framework code with the scripted model. In each, every reference experiment fails the broken variant and passes the fixed one, and the records equal the Agent Framework host's (the parity fixture), on Chat Completions and, for the two Python frameworks, the Responses API. None has run against a live model; `live.py` drives the Agent Framework hosts only.
2. ~~**Scripted Responses API model**~~ **Done.** A scripted Responses stand-in in both reference hosts stores each response and follows `previous_response_id`, and `conformance/adapters.py` runs every experiment on both APIs offline.
3. **Hosted agent services** (Microsoft Foundry Agent Service): wrap client-side function tools and the client's HTTP traffic. Exit test: a live run on a test project, with the limits of what runs server-side documented. **Offline part done:** [`integrations/foundry`](integrations/foundry) runs the refund agent as Foundry prompt agents through Agent Framework's `FoundryAgent`, against a scripted stand-in for the project's Responses endpoint, with records identical to the Agent Framework host's; [integrations](docs/integrations.md#microsoft-foundry-agent-service) documents what runs server-side and stays out of reach. The live run is pending; the host can provision the agents and run against a real project.
4. **Realistic `replace` payloads in the adapters.** Today an adapter replaces a result with a fixed label, so a stale or wrong answer that looks real needs an explicit hook. A per-operation fixture hook would let the adapters return a payload in the tool's own shape. Exit test: a live wrong-information experiment, run through an adapter in both languages, that the broken variant fails. **Offline part done:** both adapters take fixtures, and [`stale-status.json`](integrations/agents/stale-status.json) fails the broken and guarded variants in both languages with the scripted model. The live run is pending; `live.py` includes the experiment.
5. ~~**A single verdict field in `run.json`**~~ **Done** ([ADR 0007](docs/adr/0007-verdict-field.md)). Both SDKs write `verdict` (`passed`, `violation` or `incomplete`), both readers verify it, and `conformance/compare.py` compares it across the languages and rejects forged values.

## 1.2 — experimental rigor

1. ~~**Pool several runs** of one definition so that more than 100 trials can bound rare failures, with the independence assumptions stated.~~ **Done** ([ADR 0008](docs/adr/0008-pooled-and-paired-statistics.md)). `perturb pool` in both CLIs, with `Pool.Compute` / `pool()` and `Reports.WritePool` / `report_pool()`, combines up to 100 records that differ only in their seed (`run --seed N`) into `pool.json`, refuses records of different definitions, variants or host manifests, and warns on repeated seeds. [Pooling runs](docs/measurement.md#pooling-runs) states the assumptions; `conformance/compare.py` requires the two languages to write the same pool and comparison.
2. ~~**Paired analysis** for broken-versus-fixed comparisons on the same tasks, alongside the current Newcombe interval.~~ **Done** ([ADR 0008](docs/adr/0008-pooled-and-paired-statistics.md)). `comparison.json` has a `paired` object with discordant counts, Newcombe's method 10 interval and an exact McNemar p-value, for single runs and pools. Both test suites check rows of the paper's Table III; the report shows the paired line.
3. **Long-running stability**: hours-long runs with memory and latency budgets, and large-report limits.

## Not planned

- A shared native core (Rust or similar) with bindings. Revisit only if the two implementations drift in ways the conformance tests cannot catch, or if measured overhead matters ([ADR 0001](docs/adr/0001-runtime.md)).
- A transparent network proxy, calendar-based scheduling, distributed control planes and LLM judges. Explicit hooks and deterministic checks give stronger evidence for the questions Perturb answers.
