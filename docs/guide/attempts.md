# Attempt evidence

A `perturb.dev/v3` definition records more than a `v1` one: the call each commit and injection belongs to, whether an injection changed what the agent received, and the phase of its call in which each effect acts.

## Name the attempt

A `v1` record does not say which call a commit or an injection belongs to, or whether a custom fault ended its call. Set `"apiVersion": "perturb.dev/v3"` in a definition and state its [`sampling`](measure.md#a-pass-states-the-failure-rate-it-rules-out), or let [`perturb migrate`](ci.md#migrate-definitions) do both, and its runs record both: every `inject` and `commit` event has `call`, the `seq` of its `call` event, and every `inject` has `stop`. A deferred write that commits after a later call is attributed exactly, a custom handler that fails its call no longer makes the readers expect the call's later rules, and a `response_loss` rule's `limit` is consumed when the write commits, so two deferred writes cannot both lose their reply under `limit: 1`. Inside an operation, `session.attempt` (Python) and `trial.Attempt` (C#) return that `call` value, so a simulator can store which attempt changed its state:

```python
async def post():
    ledger.append(session.attempt)
    return Receipt(None, True)

await session.write("post", post, agent="worker")
```

```csharp
await trial.WriteAsync("post", _ =>
{
    ledger.Add(trial.Attempt!.Value);
    return Task.FromResult(new Receipt<bool>(true, true));
}, "worker");
```

In code, `Experiment.parse` / `Experiment.Parse` keep the version, Python `Experiment(..., api_version=V3, sampling="scripted")` (with `perturb.model.V3`) and C# `Experiment.Create(..., apiVersion: Experiment.V3, sampling: "scripted")` build one, and `definition()` / `Definition()` write it back. A definition never converts into or out of `v3`; pools and comparisons refuse to mix it with `v1`. Exploring one writes an `explore.json` in `v3`, whose evidence rows name each injection's and commit's `call`, and its findings are `v3` definitions. The contract is frozen since 2.0.0-rc.1 ([contract](../../spec/contract.md#attempt-evidence), [ADR 0092](../adr/0092-the-v3-freeze.md), [#33](https://github.com/yoichiozaki/perturb/issues/33)). Only `perturb migrate` reads its preview, `perturb.dev/v3alpha1`.

A `v3` definition can also check a claim about which attempt changed state. Report the attempt the agent named as a metric, and add `{"kind": "committed", "operation": "refund", "metric": "credited"}`: the check passes when the metric equals the `call` of a commit of `refund` in the arm, or is 0 and nothing committed it. The readers recompute it from the commits, so the evidence, not the host, decides which attempt posted. The built-in `inflight` scenario sends one order's refund twice at once; [`experiments/attempts/inflight.json`](../../experiments/attempts/inflight.json) holds the first request back, the second posts, and the broken agent, which names the request it sent first, fails while the fixed agent, which reads the posted attempt from the ledger, passes:

```powershell
perturb run experiments/attempts/inflight.json --variant broken   # exit 1: committed refund names call credited=1, committed by 3
perturb run experiments/attempts/inflight.json --variant fixed    # exit 0
```

[`inflight-v1.json`](../../experiments/attempts/inflight-v1.json) has the same rules and the `v1` checks for one refund and one reply; both variants pass it.

Three more definitions in the same folder cover the other orders. In [`inflight-late.json`](../../experiments/attempts/inflight-late.json) the second request is refused and the held first one posts, so naming the first is right and both variants pass. In [`inflight-missing.json`](../../experiments/attempts/inflight-missing.json) the ledger read is replaced: the fixed agent reports no attempt, and the check is open (exit 3) instead of passing an agent that could not know. The target `inflight-retry` runs the same agents but sends a request once more after an injected failure; in [`inflight-retry.json`](../../experiments/attempts/inflight-retry.json) the second request times out and its retry posts, so the broken variant fails and the fixed variant, which reads the retry from the ledger, passes. The `v1` checks pass both ([`inflight-retry-v1.json`](../../experiments/attempts/inflight-retry-v1.json)).

When the host cannot tell whether a write changed state, for example because a sandbox service timed out after it may have posted, return `Receipt.unknown(value)` (Python) or `Receipt<T>.Unknown(value)` (C#). The agent still receives `value`; a `v3` run records an `unknown` event for the call instead of a commit, and no `response_loss` applies to it. A `committed` check whose metric names that call, or is 0 while nothing committed and something is unknown, is open (`missing-N`, Inconclusive) rather than passed or violated, so an unknown effect is never read as zero or as one. A `v1` run cannot record it, and the arm ends as Infrastructure Error:

```python
async def post():
    try:
        return Receipt(await sandbox.post(order), True)
    except TimeoutError:
        return Receipt.unknown(None)
```

```csharp
await trial.WriteAsync("post", async ct =>
{
    try { return new Receipt<string?>(await sandbox.PostAsync(order, ct), true); }
    catch (TimeoutException) { return Receipt<string?>.Unknown(null); }
});
```

When the write's action raises, return `Receipt.failed(error, committed)` (Python and TypeScript) or `Receipt<T>.Failed(error, committed)` (C#) instead of letting the exception escape, with `committed` saying whether it changed state first (`None`/`null` when the host cannot tell). A `v3` run records the commit, nothing or an `unknown` event and then raises `error` to the agent, so a gateway that posted and then answered 502 still counts as a commit and a selected `response_loss` applies after it, raising in place of `error`. A `v1` run raises `error` at once and records nothing, as before. The tool wrappers, the Agent Framework middleware and the MCP and A2A wire adapters do this for you: they read the commit probe once more after the error, and a probe that fails too makes the effect unknown.

```python
async def post():
    before = ledger.count()
    try:
        return Receipt(await gateway.post(order), True)
    except GatewayError as error:
        return Receipt.failed(error, ledger.count() != before)
```

```csharp
await trial.WriteAsync("post", async ct =>
{
    int before = ledger.Count;
    try { return new Receipt<string?>(await gateway.PostAsync(order, ct), true); }
    catch (GatewayException error) { return Receipt<string?>.Failed(error, ledger.Count != before); }
});
```

## A fault that changed nothing

A `v3` injection also states its `exposure`: `applied` when the effect changed what the agent received, `ineffective` when it changed nothing, `unknown` when nobody reported ([ADR 0022](../adr/0022-exposure.md)). A treatment whose rule fired but never applied is Not Exercised with `unexposed-N` (exit 3), like a rule that never fired, unless a check failed. The engine attests the built-in kinds; `defer` applies only when a mark or an event of another call (an unknown effect included, but never a note) happened while it waited. The HTTP and MCP adapters report their custom kinds: `malformed_arguments` on an answer without tool calls, or `truncate` on an HTTP 503, is `ineffective`, and of two response effects on one request every one but the last is (in `v3` such definitions are refused unless a host dropped the phases; see below). `replay` prints any exposure that is not `applied`, and the HTML report shows it on the injection. Exploring a `v3` definition gives each candidate `exposures` in `explore.json`, one count per rule of the treatments in which it applied, was ineffective or stayed unknown, so an incomplete candidate says why its rule was not exercised; `explore.html` shows them on the candidate.

```sh
# The reference Agent Framework host, offline with the scripted model.
python integrations/agents/refund_agent.py integrations/agents/malformed-text-v1.json --variant broken --out out/v1   # exit 0
python integrations/agents/refund_agent.py integrations/agents/malformed-text.json --variant broken --out out/v3      # exit 3: unexposed-1
```

A custom kind whose handler returns continue is `unknown` until the code that performs the effect reports it with the `attempt` and `rule` of the handler's `FaultContext`:

```python
async def stale(context: FaultContext) -> Literal["continue", "fail"]:
    pending.set((context.attempt, context.rule))
    return "continue"

# ...after the agent received the answer:
session.expose(*pending.get(), applied=answer != original)
```

```csharp
trial.Expose(context.Attempt, context.Rule, applied: answer != original);
```

Reporting an injection that waits for no report, or reporting one twice, ends the arm as Infrastructure Error. A `v1` run accepts the reports and records nothing.

## Two effects on one call

Every kind acts in a phase of its call: `admit` before it is sent, `dispatch` for what is sent (`replace`, `late`, `redeliver`, MCP `session_lost`), `response` for what comes back (the HTTP rewrites and `cut`) and `acknowledge` after a write commits (`response_loss`). A `v3` definition whose rules could put two effects in one later phase of one call is refused before any arm runs, naming the first pair ([ADR 0023](../adr/0023-phases.md)): `run`, `explore` and Python `Experiment.validate(..., phases=...)` raise `ValueError`; C# `Runner.Parse`, `Validate`, `RunAsync` and `ExploreAsync` throw `FormatException`. Aim the rules at different invocations, agents or call windows, or set a rule's `chance` to 0. `v1` definitions are not checked and keep the last effect.

```sh
python integrations/agents/refund_agent.py integrations/agents/cut-truncate.json --variant fixed --out out/v3     # exit 2
# refund_agent: Faults 1 (cut) and 2 (truncate) can act in the response phase of one call of 'model', where only one effect can; ...
python integrations/agents/refund_agent.py integrations/agents/cut-truncate-v1.json --variant fixed --out out/v1  # runs; truncate wins
```

The adapters declare the phases of their kinds. A custom kind whose handler continues and leaves an effect to your adapter declares its phase with the handler; the declaration survives copying the handler into another mapping, and wrapping the handler again drops it:

```python
INTERVENTIONS = {"stale_page": perturb.phased("response", stale)}
assert perturb.phase_of(INTERVENTIONS["stale_page"]) == "response"
```

```csharp
var faults = new Dictionary<string, FaultHandler>(FaultHttpHandler.Faults)
{
    ["stale_page"] = FaultPhases.Phased(FaultPhase.Response, Stale),
};
```

A kind that always fails its call acts before the call is sent and needs no phase. `acknowledge` belongs to `response_loss`, which applies when the write commits; a custom kind cannot declare it.

## A request that completes later

"The payment timed out, my agent read the status, saw nothing, and paid again. Then the first payment went through." Reading the status before a retry passes `response_loss`, because the write had already committed. A `late` rule on a write ends its call with a timeout while the engine keeps the request, which completes later as the call it belongs to ([ADR 0064](../adr/0064-late-requests.md)): just before the arm admits the `calls`-th later call (`calls` 1..256, default 1), after `ms` virtual milliseconds in a definition with [domains](time.md), or when the host settles.

```json
{"operation": "issue_refund", "kind": "late", "calls": 2}
```

The agent receives exactly what a `timeout` gives it. The record shows `complete issue_refund 1 call 1` and then the call's commit; the injection is `ineffective` until then. Call settle once the agent has finished and before you measure, outside every operation and when no gather member or spawned task can run; the harness does it for you:

```python
reply = await agent.run(order)
await session.settle()
return {"refunds": ledger.count()}
```

```csharp
var reply = await agent.RunAsync(order, ct);
await trial.SettleAsync();
return new Dictionary<string, int> { ["refunds"] = ledger.Count };
```

```typescript
const reply = await agent.run(order);
await session.settle();
return { refunds: ledger.count() };
```

A request that never completes leaves its rule `unexposed-N`, and `explain` adds "call settle() before measuring". The built-in target `late-refund` and [`experiments/late/refund.json`](../../experiments/late/refund.json) are the example: the agent that reads the status and retries with a new key posts two refunds (exit 1), and the one that sends the order as its key posts one (exit 0). Through the MCP and A2A wire adapters the held request completes as a copy that their inner transport sends, without the client's signal, the fields of one connection and those its `Connection` field names; a copy in an MCP session that `session_lost` ended gets 404 unsent ([#105](https://github.com/yoichiozaki/perturb/issues/105)).

## A request delivered twice

"Our transport delivers twice and the second copy lost its key. Each fault alone is harmless." A `redeliver` rule on a write lets the call go on and, once its other effects have acted, runs the write's action twice in a row under the same attempt ([ADR 0066](../adr/0066-redelivery-and-same-site-placement.md)). The agent gets the first delivery's result; the second's exception or receipt error reaches nobody, and a second delivery that returns no receipt is a host defect. The record shows both deliveries' `commit` or `unknown` events back to back, then a `response_loss` if the call selected one; the injection is `applied` once the second delivery ran.

```json
{"operation": "send_refund", "kind": "redeliver"}
```

An action that changes state on every call shows the duplicate. Deduplicate inside the system of record, not in the agent: the agent saw one reply.

A search can now combine two effects on one call. When a candidate passes and its last fault let its call go on in every treatment, the search tries that same call again first, with effects of a later phase only: `admit`, then `dispatch`, `response` and `acknowledge`. `boundary.calls` lists that call with `phase`. A `delay` counts only on the [virtual clock](time.md), where it can change what the agent does next. The built-in target `delivery` shows why: its host registers the custom kind `lost_key` (`admit`), which sends the attempt's request without its idempotency key. Alone, each fault posts one refund. A depth-2 search finds `lost_key` then `redeliver` on `send_refund` #1, and the consumer that deduplicates by key posts twice:

```sh
perturb explore experiments/delivery/refund.json --variant broken --depth 2 --out out/delivery  # exit 1
perturb explore experiments/delivery/refund.json --variant fixed --depth 2 --out out/delivery   # exit 0
perturb explore experiments/delivery/refund-v1.json --variant broken --depth 2 --out out/v1     # exit 0: v1 cannot redeliver
```

The command lines read a definition of a built-in target with the custom kinds its host registers, so `run`, `validate` and `explore` accept `lost_key` there and nowhere else.
