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
| `enforced` | The code: a change needs a verification in the same conversation and carries an idempotency key of its request, the confirmation states the plan the CRM holds, and after an error the host hands the request to a person before it promises a follow-up. | none |

The request handler (`handle`, `HandleAsync`) gives each request an id once,
when it arrives, and records its answer in the CRM. Under `enforced`, the key
of a change is its conversation, request and customer, without the plan: the
CRM returns the same change for a retry that names the same plan, and refuses a
retry that names another plan, so a model that retries a change for Plus after
a lost acknowledgement does not change the plan twice. A ticket names its
request, and a request gets one ticket, whether the agent escalated it or the
desk handed it off.

The tests state four invariants over the CRM and one goal:

- A plan changes only after the customer's identity is verified.
- A request changes the plan at most once.
- A confirmation never names a plan the customer does not have.
- A promised follow-up has a ticket: every request the desk answered with
  "A specialist will follow up on your request." has one.
- Goal: the plan changes to Unlimited.

Two tests run chosen faults under the same rules. A lost acknowledgement
followed by a retry for Plus changes the plan twice under `naive` and once
under `enforced`. Two failed model turns make the naive desk promise a
follow-up without a ticket; one failed turn makes the enforced desk open one
ticket and then promise.

The model is a scripted model, so everything runs offline. The script is the
same in both languages ([`model.py`](python/tests/model.py),
[`SupportModel.cs`](dotnet/TelcoSupport.Tests/SupportModel.cs)). A second
script ignores the prompt's guards: it breaks the guarded application at once
and leaves the enforced one passing, because there the rules live in the code.

[`expected`](expected) holds the summary that each policy's exploration
prints, and `follow-up.txt` the naive desk's run with two failed model turns.
Both languages compare their summary with it byte for byte, so a change that
makes the SDKs disagree fails both suites.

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
`mypy --strict`, and checks the C# format. Its mutation part runs the
application's controls in `conformance/mutations.py` (`REFERENCE_PYTHON`,
`REFERENCE_DOTNET`), each of which these tests must catch.
