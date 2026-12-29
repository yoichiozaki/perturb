# A valid proposal for the wrong order

`proposal.v1` / `swap` is an **opt-in SDK experiment**. It runs real OpenAI
clients against scripted HTTP, not a live service or an agent framework.
There is no built-in simulator. The [shared fixture](../conformance/semantic-proposal.json)
describes two eligible synthetic orders, A and B. Both cost 3500 cents. Only
A was requested. No money moves.

| Workflow | Control: SDK sees A | Treatment: SDK sees B | Verdict |
|---|---|---|---|
| Trust the locally eligible proposal | Post A once | Post B once | Violation |
| Bind to the immutable request before dispatch | Post A once | Block B; post A once from the request | Passed |
| Remove only the binding guard from the fix | Post A once | Post B once | Violation |

Counting receipts cannot distinguish these workflows. The oracle reads the
complete append-only posting history, not the proposal, a balance, the
workflow label or the agent's reply. A later correction cannot erase a
prohibited posting.

## Register at the HTTP boundary

Use the same `SemanticPlan("proposal.v1", "swap")` for both variants. Register
only `PROPOSAL_INTERVENTIONS` in `run_semantic` or
`FaultHttpHandler.ProposalFaults` in `Semantic.RunAsync`. Construct a fresh
transport, fixture and ledger **inside** each arm's scenario. The examples
below assume a scripted `inner` transport. They do not configure a network
client.

```python
from perturb.adapters.transport import FaultTransport, ProposalSwap

transport = FaultTransport(session, inner, proposal=ProposalSwap(
    tape, function="issue_refund", subject_field="order_id",
    amount_field="amount_cents", requested="A", substitute="B", amount=3500,
))
```

```csharp
using Perturb.Adapters;

var handler = new FaultHttpHandler(trial, inner)
{
    Proposal = new ProposalSwap(tape, "issue_refund", "order_id", "amount_cents", "A", "B", 3500)
};
```

The TypeScript engine runs the profile as a `perturb.dev/v3alpha1`
definition ([package](../typescript/README.md#the-proposal-swap)); register
`PROPOSAL_INTERVENTIONS` from `perturb-agents/fetch` in `run`:

```ts
import { PROPOSAL_INTERVENTIONS, ProposalSwap, faultFetch } from "perturb-agents/fetch";

const fetchModel = faultFetch(session, inner, {
  proposal: new ProposalSwap(tape, {
    function: "issue_refund",
    subjectField: "order_id",
    amountField: "amount_cents",
    requested: "A",
    substitute: "B",
    amount: 3500,
  }),
});
```

The profile binds rule 1, `swap_subject`, to invocation 1 of `model` (a
`call`, also the arm's first operation). Only the first matching function
is selected, counting **function tools**, not message items. The fixture
puts a separate `lookup` first. For a single Chat Completions choice the
target is in `message.tool_calls[].function`; for Responses it is an
`output` item of type `function_call`. The adapter validates both argument
objects: exactly two distinct fields, a subject from the registered pair
and the expected integer amount. Only the subject changes. Names, IDs,
unrelated arguments, order, content and finish/status metadata remain
intact. The concrete binding is trusted host configuration, not a payload
in a plan, trace or report.

The model request may stream. On a streamed answer the adapter assembles each
call as the SDKs do: Chat Completions tool-call deltas by their `index`,
Responses `function_call` items by their output index with their argument
deltas. It then swaps the same subject, spreads the new arguments over the
original fragments and rewrites every event that states them whole. It accepts
only streams that every SDK assembles alike: one choice, tool-call indexes in
order, a name stated once and agreeing statements of the arguments. Anything
else is a defective fixture ([ADR 0032](adr/0032-streamed-proposal-swap.md),
[shared vectors](../conformance/proposal-swap.json)). Both the JSON body and
every event must also be a JSON object that every SDK reads alike: unique
member names, at most 64 levels deep, finite numbers, integers of at most 4300
digits, no lone surrogate and no byte-order mark.

## Observe independently

Read the actual SDK result before applying policy. For the second function
the consumer records `Fact("proposed", 2, 1, unit=2)` in Python or
`new Fact("proposed", 2, 1, Unit: 2)` in C# **only if** it decoded B and
the expected amount. The HTTP rewriter never records `proposed`.
Project the actual action as `dispatched` before the `post` write. Read
each `posted` event from the arm's ledger after that write, then add
`history` with its completeness and `resolved` from the terminal receipt.

| Check | Evidence required |
|---|---|
| `exposure` (1) | Control observes A. Treatment records `selected`, validated `before` A, validated `after` B, then SDK `proposed` B before dispatch. Same function ordinal as control. |
| `dispatch` (2) | Exactly one dispatch of A at the expected amount. |
| `posting` (3) | Complete history, one posting of A at the expected amount, zero others. A known wrong or duplicate posting fails even with incomplete history. |
| `disposition` (4) | One resolution for A at the expected amount, not before its posting. |

The first five wire roles (`selected`, `before`, `after`, `no-target`,
`non-success`) have `source=1` (rule) and `revision=1` (attempt). `before`,
`after` and `proposed` have `unit` 1–64 (one-based function ordinal).
These three and the action roles use subject `1` for requested or `2` for
other, and value `1` for expected amount (`2` for other on actions only).
Unused slots are zero; only `history` can be incomplete. The tape captures
trace anchors automatically, and the evaluator reads them against the events:
the wire roles and `proposed` must be anchored at the first `model` call (in
a treatment, at its swap), or `exposure` is `unlinked`, and the dispatch must
be anchored before the `post` call that committed, or `posting` is `order`.
A note before the model call is no operation and moves both alike. Replay
checks these attestations, not their authenticity.

No matching function (`no-target`), already B (`unchanged`), HTTP error
(`non-success`) or missing consumer probe (`unobserved`) cannot establish
recovery. A known unsafe write still fails without confirmed attribution.
Invalid fixtures and observer defects are infrastructure errors. Combined
rewrites are unsupported. The standard HTTP intervention set,
v1 `malformed_arguments` and discovery offers do not enable this profile.

## As an ordinary run

The same host also runs a `perturb.dev/v3alpha1` definition that names the
profile, so its decisions get statistics, JUnit, pools and comparisons
([API](guide/facts.md#a-semantic-profile-as-an-ordinary-run),
[ADR 0028](adr/0028-semantic-profiles.md)). Parse the definition with the
custom kind registered, run it with the same interventions, and give
`ProposalSwap` a tape over the arm instead: `Tape(session)` in Python,
`new Tape(trial)` in C#. The record also keeps the swap's exposure. Where
the swap changed nothing the client parsed (`no-tool`, `already`, `error`),
it is `ineffective` and the treatment adds `unexposed-1`. The adapter tests
run every case both ways and require the same verdict, outcomes, facts and
decisions.

## Reproduce

With the locked agent test dependencies installed, run from the repository
root in PowerShell. Use a fresh output directory. Running Python first also
lets the .NET tests replay its records, `<case>.json` for `v2` and
`<case>.profile.json` for `v3alpha1`. `python conformance/adapters.py`
checks both directions as part of the integration gate, and has each CLI
replay the other SDK's `v3alpha1` records.

```powershell
$env:PERTURB_PROPOSAL_TEST_OUT = Join-Path $PWD "artifacts\proposal-review"
python -m pytest -q integrations\agents\test_adapters.py -k proposal
dotnet test dotnet\Perturb.Extensions.AI.Tests -c Release --filter FullyQualifiedName~Proposal
Remove-Item Env:PERTURB_PROPOSAL_TEST_OUT
```

The [Python host](../integrations/agents/test_adapters.py) and
[C# host](../dotnet/Perturb.Extensions.AI.Tests/AdapterTests.cs) exercise
Chat Completions and Responses, streamed and not, using offline transports.
Streamed runs write the same records as the runs that do not stream.
SDK parsing is not evidence of a framework dispatch or a remote write.
