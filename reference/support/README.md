# Reference application A: telecom support

A support agent for a telecom operator, on Microsoft Agent Framework, that
changes a customer's plan. It verifies the customer's identity, reads the
current plan, checks eligibility, changes the plan and sends a confirmation.
The same application is written in [Python](python/telco_support) and in
[C#](dotnet/TelcoSupport), and neither imports Perturb. Its tests attach
Perturb to the production factory ([ADR 0037](../../docs/adr/0037-attach-an-existing-agent.md)).

Three policies show where a business rule can live:

| Policy | What guards the CRM | Findings |
|---|---|---|
| `naive` | Nothing. The prompt asks the model to retry failed tools, and the host runs the whole request again after an error. | 17, in 4 groups |
| `guarded` | The prompt: verify first, check the change's status before retrying, never confirm an unseen change. The tools and host are the naive ones. | 3, in 1 group |
| `enforced` | The code: a change needs a verification in the same conversation and carries an idempotency key, the confirmation states the plan the CRM holds, and the host hands off to a person after an error. | none |

The tests state three invariants over the CRM and one goal:

- A plan changes only after the customer's identity is verified.
- A request changes the plan at most once.
- A confirmation never names a plan the customer does not have.
- Goal: the plan changes to Unlimited.

The model is a scripted model, so everything runs offline. The script is the
same in both languages ([`model.py`](python/tests/model.py),
[`SupportModel.cs`](dotnet/TelcoSupport.Tests/SupportModel.cs)). A second
script ignores the prompt's guards: it breaks the guarded application at once
and leaves the enforced one passing, because there the rules live in the code.

[`expected`](expected) holds the summary that each policy's exploration
prints. Both languages compare their summary with it byte for byte, so a change
that makes the SDKs disagree fails both suites.

## Run

From the repository root, Python with the agents' locked stack
(`integrations/agents/requirements.lock`) and the SDK installed:

```powershell
$env:PYTHONPATH = "python;reference/support/python;reference/support/python/tests"
python -m pytest reference/support/python/tests
```

C#:

```powershell
dotnet test reference/support/dotnet/TelcoSupport.Tests
```

`conformance/adapters.py` runs both, type-checks the Python application with
`mypy --strict`, and checks the C# format.
