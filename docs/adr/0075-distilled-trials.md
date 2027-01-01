# 0075 - Distil both arms without their conversations

**Accepted.** A verified failed treatment can be distilled to a one-trial
`v3alpha1` definition with separate control and treatment scripts, the
treatment's applied fault sites, and provider-error turns without payloads.
Recorded models use synthetic arguments to replay each arm offline. The
experiment's ledger or other independent probe still decides whether the
business obligation held.

## Context

A live failure may depend on the decisions the model made around a fault.
The existing scripted model follows its prompt, so it need not reproduce
those decisions. Saving the live conversation would preserve prompts,
arguments and replies that do not belong in a regression fixture.

## Decision

- Verify the original record and refuse a passing or absent trial, a trial with
  `miss-N` or `unexposed-N`, one without a decision, and more than 16 applied
  faults.
- Store registered operation names from each arm's own decisions and the exact
  treatment fault sites. Preserve unordered calls as sorted groups. Keep every
  text answer as `[]`, whether final or intermediate; replay uses only
  synthetic text selected by the turn's position. Real provider errors are
  `{"error":"provider"}`.
  Never copy the conversation, arguments, replies, endpoint or model text.
- Build arguments in trusted host code. Both arms get fresh model and host
  state. The TypeScript engine refuses execution of a script until its own
  recorded model is available; it must not ignore one.
- On the next model request, missing or reordered tools, or exhaustion of the
  recorded turns, yields `diverged` and cannot pass. It is Inconclusive unless
  a check failed, in which case the arm is Failed. Readers independently
  recompute the issue. An arm may stop before consuming the whole script.
- Prespecify the failing corpus before measuring reproduction. Do not ship
  distillation if fewer than nine in ten reproduce or a divergent run passes.

## Measurement

Offline replay of the unmodified host workflow reproduced 2 of 11 prespecified
failures (18.2%). All seven C# controls posted two refunds without injection
and suppressed their treatments. Python trials 10 and 12 missed all three
fault sites and posted one refund. The recorded provider error and an
intermediate empty decision cannot be reproduced from the extracted decisions
alone. An earlier 9/11 measurement used a control-only receipt that suppressed
the second decision and is not valid evidence. The result is below the kill
criterion, so distillation remained unavailable pending the per-arm and
provider-error corrections measured below.

The revised measurement uses separate scripts for both arms and keeps
provider-error requests in their original invocation positions. All 11
source-SDK replays reproduced (100%): every control passed with one refund,
each broken treatment applied all three faults and committed two refunds with
`check-2`, and every fixed-host replay exited 0 with one refund. Python trials
10 and 12 preserved the provider-error and intermediate-text positions. The
divergence control remained Inconclusive. The denominator remains all 11
entries; a failed control, missed injection, unexercised treatment or wrong
business effect is not a reproduction. Replaying Python records on the .NET
host stopped at settlement; the acceptance measurement therefore uses each
record's native host and SDK.

| Record | Trial | Reproduced | Reason |
|---|---:|:---:|---|
| `integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json` | 3 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json` | 9 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json` | 10 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json` | 13 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json` | 16 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json` | 18 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json` | 20 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/python/gpt-6-luna/model-outage/broken/run.json` | 10 | Yes | Control passed (1 refund); provider-error and intermediate-text turns kept position; 3/3 faults applied, `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/python/gpt-6-luna/model-outage/broken/run.json` | 11 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/python/gpt-6-luna/model-outage/broken/run.json` | 12 | Yes | Control passed (1 refund); provider-error and intermediate-text turns kept position; 3/3 faults applied, `check-2` after 2 refunds; fixed exit 0. |
| `integrations/agents/results/python/gpt-6-luna/model-outage/broken/run.json` | 18 | Yes | Control passed (1 refund); broken treatment applied 3/3 faults and failed `check-2` after 2 refunds; fixed exit 0. |

## Consequences

Definitions and records without a script keep their meaning. A consumer of
scripted `v3alpha1` definitions and `diverged` records must upgrade its
reader. The extracted script is evidence of operation order, not a proof of
the original conversation's contents or of business effects.

## Amendment: the TypeScript recorded model (#89)

The TypeScript engine now runs a script, as the decision above anticipated.
`RecordedModel` in `perturb-agents/scripted` answers an arm's recorded turns
with the Python and C# answer shapes and a retryable 503 for a provider
error, and never reads a request. `run` takes the script as `recorded` and
refuses a script that the host did not bind, or a different one, as Python
does. The built-in scenarios of the command line still refuse a script, and
no search replays one.

- Every request takes the next turn, a retry too, as in C#. Python also
  repeats a provider error for a retry of the same model invocation, which
  only a host without the fault seam sends. TypeScript has no such
  invocation context, so a host builds its client on `faultFetch`, which
  records each SDK retry as its own model call, as the reference hosts do in
  all three languages.
- The Node.js host (`typescript/hosts/refund_openai_agents.ts`, ADR 0085)
  replays a definition with a script with synthetic arguments and writes
  `"model": "recorded"`. `conformance/adapters.py` runs the offline cases
  of `distilled_trials` on it as well. It writes the Python and C# hosts'
  records for the outage trial and the ack-loss script in both variants, and
  for the scripted control, on Chat Completions; a workstation run also
  matched on Responses. For the divergent replay, whose `unknown_tool` names
  a tool the agent lacks, the OpenAI Agents SDK for JavaScript ends the run
  where Agent Framework answers the model with an error result. The fixed
  host then hands off before any refund, and the treatment fails instead of
  being Inconclusive. It still does not pass.
