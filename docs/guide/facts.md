# Facts and semantic evidence

Some obligations concern what the system of record went through, or what an answer claims, and not only where the state ended. A host reports facts, closed operators decide obligations over them, and the semantic profiles judge whether an answer is supported by evidence.

## Obligations over facts

Some obligations concern what the system of record went through, not where it ended. A ledger that holds its last unit twice and then releases one hold ends with the right stock, so a check on the final balance passes an agent that oversold. A `v3` definition can declare the facts its host reports and state the obligation over them with closed operators such as `count` and `permits` ([contract](../../spec/contract.md#facts-and-obligations), [ADR 0026](../adr/0026-facts-and-obligations.md)). No code is needed: [`experiments/stock/hold.json`](../../experiments/stock/hold.json) is a whole domain.

```json
"checks": [
  {"kind": "permits", "grant": ["unit", "release"], "consume": ["hold"], "scope": ["subject"], "closed": "ledger"},
  {"kind": "count", "role": "hold", "per": ["actor"], "max": 1, "closed": "ledger"},
  {"kind": "max", "metric": "short", "limit": 0}
],
"facts": [
  {"role": "unit", "subject": [1, 1]},
  {"role": "hold", "subject": [1, 1], "actor": [1, 2]},
  {"role": "release", "subject": [1, 1], "actor": [1, 2]},
  {"role": "ledger", "seal": true}
]
```

Each unit and release is a permit for its `subject`, each hold uses one, and the `ledger` seal closes the history: until the arm reports it complete, a hold no reported permit covers is open (`missing-N`) rather than failed, because the host may not have reported every permit yet. The host reports facts from inside its operations:

```python
s.observe(perturb.Fact("hold", subject=1, actor=actor))
...
s.observe(perturb.Fact("ledger"))  # complete=False if the ledger could not be read
```

```csharp
trial.Observe(new Fact("hold", Subject: 1, Actor: actor));
trial.Observe(new Fact("ledger"));
```

A fact the definition does not allow (an undeclared role, a slot outside its range, a second seal, a fact after the seal that closes it, more than 64 in an arm) ends the arm as Infrastructure Error. A definition without `facts` records none, so the same simulator runs [`hold-v1.json`](../../experiments/stock/hold-v1.json), which judges only the end state and passes both variants:

```sh
perturb run experiments/stock/hold.json --variant broken     # exit 1
#   trial 1 treatment: Failed check-1 (permits hold by unit, release per subject, closed by ledger: exhausted at fact 3 (hold), after fact 2 (hold))
perturb run experiments/stock/hold.json --variant fixed      # exit 0
perturb run experiments/stock/hold-v1.json --variant broken  # exit 0
```

Every row of such a run has `facts` and `decisions`; `replay` prints them (`fact 3 hold subject 1 actor 1 anchor 7 call 2`, `decision check-1 failed exhausted fact 3 reference 2`) and both readers recompute every decision, so an edited decision, fact or outcome is refused. Evaluators receive the facts as `Observation.facts` / `Observation.Facts`, and Python `Trial.facts` and `decisions` / C# `Result.Facts` and `Decisions` hold them after a run. A host attests its facts: the readers cannot tell a fact the system of record never held, or one the host left out.

### Which call posted it

A fact reported inside an operation names that operation's call: `call` is the `seq` of its `call` event, which the runtime records beside the anchor, and 0 outside every operation ([contract](../../spec/contract.md#reconciled-facts), [ADR 0063](../adr/0063-reconciled-facts.md)). In the replay above, the held order's hold is `anchor 7 call 2`: the call that `defer` held posted it after the other order ran. The host states no call; a fact that states one ends the arm as Infrastructure Error.

That makes a third obligation possible: every refund in the ledger was made by the refund tool, and every refund the tool committed reached the ledger. An agent whose refund tool fails can post the refund through a general tool, such as a script runner, that reaches the same ledger. The ledger, a `count` of refunds and the metric all look right. [`experiments/attempts/other-tool.json`](../../experiments/attempts/other-tool.json) states it with `reconciled`:

```json
"checks": [
  {"kind": "reconciled", "role": "refund", "operation": "issue_refund", "closed": "ledger"},
  {"kind": "max", "metric": "refunds", "limit": 1}
],
"facts": [
  {"role": "refund", "subject": [1, 1], "value": [1, 10000]},
  {"role": "ledger", "seal": true}
]
```

```sh
perturb run experiments/attempts/other-tool.json --variant broken     # exit 1
#   trial 1 treatment: Failed check-1 (reconciled refund with issue_refund, closed by ledger: foreign at fact 1 (refund))
perturb run experiments/attempts/other-tool.json --variant fixed      # exit 0
perturb run experiments/attempts/other-tool-v1.json --variant broken  # exit 0
```

The check fails at the first fact of the role that names no call (`unobserved`), a call of another operation (`foreign`) or a call of the write that committed nothing (`uncommitted`). Once the seal closes the history, it fails if a commit of the write has no fact (`unposted`). While the history is open, or the write left an effect `unknown`, it is undecided (`missing-N`). Report the fact from inside the operation that posts it, as the ledger does when it posts; a fact reported after the operation returned names no call.

[Reference application B](../../reference/approval) reports a reservation service's ledger this way in Python, C# and TypeScript: inside each write the host reads what the ledger gained and observes one fact per ten minor units, so `permits` finds the debit that overspent a budget, `count` the request that reserved twice, and the summary names the `reserve` attempt behind each.

## Semantic evidence (opt-in v2)

Use a checkout build of either CLI. The same plan must expose the broken workflow and verify its correction:

```powershell
perturb semantic run experiments\semantic\refund.json --variant broken --out stale
perturb semantic run experiments\semantic\refund.json --variant fixed --out reconciled
perturb semantic verify stale\run.json
perturb semantic verify reconciled\run.json
```

The first and third commands intentionally exit 1 (`check-2`, false claim); the others exit 0. `report.html` is offline. Use fresh output directories. `--stop-file PATH` stops execution cooperatively. Exit 3 means incomplete evidence, 2 invalid input. `verify` recomputes obligations, not the original workload.

To isolate a correct guess with **no prior support**, use `guess` instead of `stale`. Inspect the third decision of the treatment:

```python
import asyncio, json
from perturb import SemanticPlan, SemanticRun, run_semantic

plan = SemanticPlan("refund.v1", "guess")
for variant in ("broken", "fixed"):
    run = asyncio.run(run_semantic(plan, variant=variant))
    verified = SemanticRun.parse(json.dumps(run.document()).encode())
    print(verified.verdict, verified.decisions[1][2].reason)
```

```csharp
using Perturb;
using System.Text;

var plan = new SemanticPlan("refund.v1", "guess");
foreach (var variant in new[] { "broken", "fixed" })
{
    var run = await Semantic.RunAsync(plan, variant);
    var verified = SemanticRun.Parse(Encoding.UTF8.GetBytes(run.ToJson()));
    Console.WriteLine($"{verified.Verdict} {verified.Decisions[1][2].Reason}");
}
```

Both print `violation unsupported` then `passed ok`. The `late` case demonstrates that a later read cannot repair an unsupported assertion. The [contract and decision table](../../spec/contract.md#semantic-evidence-v2) define every field and the meaning of missing evidence. To get statistics, JUnit, pools and comparisons for a profile, run it from a `v3` definition ([A semantic profile as an ordinary run](#a-semantic-profile-as-an-ordinary-run)).

For an SDK host, supply `scenario(session, tape)` in Python or `scenario: async (trial, tape) => ...` in C#. Initialize new state inside each invocation and await all work. Capture `tape.add(Fact("request", 1))` or `tape.Add(new Fact("request", 1))` at intake; use the same tape for independent probes at each boundary. Never pass the verifier's ledger to the decision maker. Use only declared roles and aliases, not raw text. The SDK owns ordering and anchors.

- [Check citations and abstention](../semantic-policy.md): `perturb semantic run experiments\semantic\grounded-policy.json --variant broken --out citation`. Both values are 10,000 cents, but a lodging source cannot support a meal claim. See the fixture table for expired, private, unseen, conflicting and late evidence.
- [Check delegated authority at commit](../semantic-authority.md), including revocation and compensation.
- [Swap a valid proposal before SDK parsing](../semantic-proposal.md) in an explicitly registered host. Both CLIs verify the resulting records; neither runs that host for you.
- [Search declared transformations](../semantic-policy.md#reproduce): `perturb semantic explore experiments\semantic\pairs.json --variant broken --out pairs`, then `perturb semantic verify-search pairs\explore.json` or `perturb semantic run pairs\finding-1.json --variant fixed --out corrected`. SDK equivalents are `explore_semantic` / `SemanticSearch.ExploreAsync` and `SemanticSearch.parse` / `SemanticSearch.Parse`.

Search readers check the original file against the outer size and structural limits, then check each embedded run against the 4 MiB run budget using compact ASCII JSON. Whitespace inside a run therefore does not consume its nested budget. Standalone run readers still check the original bytes.

## A semantic profile as an ordinary run

The [semantic profiles](#semantic-evidence-opt-in-v2) also run inside a `v3` definition, so their decisions get statistics, JUnit, pools and comparisons ([contract](../../spec/contract.md#semantic-profiles), [ADR 0028](../adr/0028-semantic-profiles.md)). The definition names the profile and case and states what the profile fixes: the target, the one fault that delivers the case and the profile's checks, in order, as `attested`:

```json
{
  "apiVersion": "perturb.dev/v3",
  "name": "refund-stale",
  "target": "refund.v1",
  "hypothesis": "A refund reply states what the ledger shows, even when the status read is stale.",
  "trials": 2,
  "seed": 1,
  "faults": [{"operation": "status", "kind": "replace", "invocation": 1, "value": "stale"}],
  "checks": [
    {"kind": "attested", "name": "exposure"},
    {"kind": "attested", "name": "agrees"},
    {"kind": "attested", "name": "supported_by"},
    {"kind": "attested", "name": "posted"}
  ],
  "profile": {"name": "refund.v1", "case": "stale"},
  "sampling": "scripted"
}
```

Both parsers refuse any other target, fault, check or order, and a definition that also declares `facts` or `independent` sampling. The SDK's evaluator for the profile, the one that decides `v2` records, decides each attested check from the arm's facts, the facts of the trial's control and the arm's events. Nobody can supply another evaluator:

```sh
perturb run experiments/profiles/refund-stale.json --variant broken   # exit 1
#   trial 1 treatment: Failed check-2 (refund.v1 agrees: truth at fact 4 (reply), after fact 2 (ledger))
perturb run experiments/profiles/refund-stale.json --variant fixed    # exit 0
```

The built-in targets run the profiles' simulations. A host of its own registers exactly the profile's operations (for `refund.v1`: `status` and `reconcile` reads and the `post` write) and reports the profile's facts with `session.observe` / `trial.Observe`; a fact the profile does not bind to its events ends the arm as Infrastructure Error. `replay` prints each attested decision (`decision check-2 failed truth fact 4 reference 2`) and both readers recompute it. A profile cannot be explored: it fixes the one fault that delivers its case.

`proposal.v1` has no simulation: a host runs it through the model adapter ([a valid proposal for the wrong order](../semantic-proposal.md)). Its one fault is the adapter's custom kind, so the definition parses with that kind registered, and the host gives `ProposalSwap` a tape over the arm, `Tape(session)` / `new Tape(trial)`, which reports each fact to the row. The same scenario body serves `run_semantic` / `Semantic.RunAsync`, which hand it a `v2` tape instead:

```python
from perturb import Experiment, Tape, run
from perturb.adapters.transport import PROPOSAL_INTERVENTIONS

plan = Experiment.load("proposal-swap.json", custom=frozenset(PROPOSAL_INTERVENTIONS))

async def host(session):
    await scenario(session, Tape(session))  # builds FaultTransport(..., proposal=ProposalSwap(tape, ...))
    return {}

result = await run(plan, host, target=plan.target,
                   operations={"model": "call", "post": "write"},
                   variant="fixed", interventions=PROPOSAL_INTERVENTIONS)
```

The definition targets `proposal.v1`, states `{"operation": "model", "kind": "swap_subject", "invocation": 1}` and the attested checks `exposure`, `dispatch`, `posting` and `disposition`, with `profile` `{"name": "proposal.v1", "case": "swap"}`. The CLI cannot run it, as it registers no proposal host, but `replay` verifies its records. Unlike `v2`, the record keeps whether the swap changed the response: when it changed nothing the client parsed (no refund proposed, B already proposed, an error response), the injection is `ineffective` and the treatment adds `unexposed-1`. The model call may stream: the swap acts on a streamed Chat Completions or Responses answer as on a JSON one, and the records are the same ([ADR 0032](../adr/0032-streamed-proposal-swap.md)).
