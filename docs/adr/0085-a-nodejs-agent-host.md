# 0085 - A Node.js agent host

**Accepted.** [`typescript/hosts/refund_openai_agents.ts`](../../typescript/hosts/refund_openai_agents.ts)
runs the reference refund agent on the OpenAI Agents SDK for JavaScript and
the TypeScript engine. `conformance/adapters.py` runs it as the host
`openai-agents/typescript`, beside the Python and .NET hosts, and requires
their evidence from it
([#89](https://github.com/yoichiozaki/perturb/issues/89), third slice).

## Context

- The TypeScript engine's seams were each tested on their own: `faultFetch`
  under the OpenAI SDK for Node.js, `instrumentTools` on the options of the
  Agents SDK's `tool`, and the scripted model
  ([ADR 0084](0084-typescript-scripted-model.md)). No framework's agent loop
  had run an experiment file on that engine. The host matrix, which holds
  every framework to one record per experiment and variant, held only Python
  and .NET hosts.
- The engines were compared on the command line (`conformance/compare.py`),
  where Perturb drives the scenario. An agent host is where a framework
  drives it. Retries, error types and the reading of a failed body come from
  the vendor's code, so only a host shows whether a fault reaches the agent as
  it does in the other languages.

## Decision

- **The host.** It is the twin of
  [`integrations/openai_agents/refund_openai_agents.py`](../../integrations/openai_agents/refund_openai_agents.py):
  the same experiment files, tools, prompts, variants, ledger, token meter and
  model rule, 2 retries (3 attempts), `errorNote: "provider_error"`, and
  tracing turned off. `instrumentTools` wraps the tool options before `tool`
  builds the tools. `faultFetch` wraps the scripted model's `fetch` under
  `new OpenAI({ fetch })`, and `--api` picks `OpenAIChatCompletionsModel` or
  `OpenAIResponsesModel`. It takes the flags of the Python hosts: `--variant`,
  `--api`, `--out`, `--explore`, `--depth` and `--budget`. Its manifest names
  `@openai/agents 0.25.0`, `openai 7.80.0` and `perturb.sdk: typescript`.
- **Build, not package.** The package's `tsconfig.json` includes `hosts`, so
  `npm run build` writes `dist/hosts/refund_openai_agents.js`. The package
  ships `dist/src` only. The host imports the vendor SDKs, which are
  development dependencies, and no module of the package imports the host.
- **The harness.** `HOSTS` runs `node typescript/dist/hosts/refund_openai_agents.js`
  on both APIs. `adapters.py` refuses to start if the build is missing. Each
  `adapter-hosts` shard installs Node.js 22 and builds the engine before the
  hosts run (`scripts/qualify.py`, `scripts/workflows.py`, `ci.yml`).
- **The evidence required.**
  - Every reference experiment and the stop run give the Agent Framework
    host's record.
  - The malformed call is `refused`, the record of the Python OpenAI Agents
    host.
  - The filtered reply is `raised`: the SDK throws `ModelRefusalError` on
    Chat Completions and `ModelBehaviorError` on Responses, as in Python, with
    the same record.
  - Exploring `safety.json` tries the same 47 faults. It finds what the
    Python OpenAI Agents host finds, plus `cut` on model call 3.
- **A lost connection is a provider error.** The Node.js SDK reads a whole
  body after its retry loop, so a `cut` of a body that is not streamed
  reaches the agent as `fetch`'s `TypeError`; the Python SDK retries it. A
  Node.js application has to treat that `TypeError` as a failed request,
  because `fetch` rejects every lost connection with it. The host does: it
  catches `OpenAI.APIError`, the SDK's `AgentsError` and `TypeError` from
  `run`. It first caught only the first two. The cut then escaped as an
  Infrastructure Error, and the exploration was incomplete. After the refund,
  the broken host runs the agent again on the cut and refunds twice.
  `unsafe()` adds that finding for the TypeScript host.

## Consequences

- One definition runs on one framework in three languages, and the harness
  holds the records to one another. The matrix grows from 26 to 28 framework,
  language and API hosts, and from 638 to 676 host runs.
- The cut on model call 3 is the first finding that depends on the language
  of one vendor's SDK. An agent that retries failed requests is unsafe on
  Node.js where it is safe in Python, because the SDK does not retry this
  failure for it.
- Not covered yet: a live model, streaming, other JavaScript frameworks
  (Vercel AI SDK, LangChain.js), MCP and A2A hosts, and a TypeScript harness
  that attaches to an existing agent. These remain in #89.
