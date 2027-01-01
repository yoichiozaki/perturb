# Reference application A: telecom support

A support agent for a telecom operator that changes a customer's plan. It
verifies the customer's identity, reads the current plan, checks eligibility,
changes the plan and sends a confirmation. The same application is written in
[Python](python/telco_support) and [C#](dotnet/TelcoSupport) on Microsoft Agent
Framework, and in [TypeScript](typescript/src) with a tool loop of its own on
the official OpenAI SDK. None of them imports Perturb. Their tests attach
Perturb to the production factory ([ADR 0037](../../docs/adr/0037-attach-an-existing-agent.md),
[ADR 0087](../../docs/adr/0087-typescript-attach-harness.md)).

Three policies show where a business rule can live:

| Policy | What guards the CRM | Findings |
|---|---|---|
| `naive` | Nothing. The prompt asks the model to retry failed tools, and the host runs the whole request again after an error. | 22, in 4 groups |
| `guarded` | The prompt: verify first, check the change's status before retrying, never confirm an unseen change. The tools and host are the naive ones. | 4, in 2 groups |
| `enforced` | The code: a change needs a verification in the same conversation and carries an idempotency key of its request, the confirmation states the plan the CRM holds, and after an error the host hands the request to a person before it promises a follow-up. | none |

The request handler (`handle`, `HandleAsync` in C#) gives each request an id once,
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
same in the three languages ([`model.py`](python/tests/model.py),
[`SupportModel.cs`](dotnet/TelcoSupport.Tests/SupportModel.cs),
[`model.ts`](typescript/test/model.ts)). A second script ignores the prompt's
guards: it breaks the guarded application at once and leaves the enforced one
passing, because there the rules live in the code.

The TypeScript tests also leave `change_plan` unwired. Perturb cannot see a
JavaScript function that the host forgot to wire, so the arm ends as
Infrastructure Error when the agent offers that tool to its model, before the
model can ask for it.

[`expected`](expected) holds the summary that each policy's exploration
prints, and `follow-up.txt` the naive desk's run with two failed model turns.
Each language compares its summary with it byte for byte, so a change that
makes the SDKs disagree fails their suites. The three also write the same files
for every exploration, apart from the manifest, which names the SDK, and the
`gather` flag of Agent Framework's concurrent tool calls in Python.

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

TypeScript, with Node.js 22.18 or later, which runs the sources as they are:

```powershell
npm ci --prefix typescript --ignore-scripts
npm run --prefix typescript build
npm ci --prefix reference/support/typescript --ignore-scripts
node --test reference/support/typescript/test/support.test.ts
```

`conformance/adapters.py` runs the three, type-checks the Python application
with `mypy --strict` and the TypeScript one with `tsc`, and checks the C#
format. It compares the files that they write, then verifies and compares every
exploration in the three command lines. The application's controls in
`conformance/mutations.py` (`REFERENCE_PYTHON`, `REFERENCE_DOTNET`,
`REFERENCE_TYPESCRIPT`) must each fail these tests: the first two run in the
adapter gate's mutation part, the third with the TypeScript controls.
