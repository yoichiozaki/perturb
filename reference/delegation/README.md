# Reference application D: delegation over A2A and MCP

A purchasing department has two agents and a system of record. The buyer
delegates each purchase request to the approvals agent over Agent2Agent (A2A).
The approvals agent asks the buyer to confirm the request (its task waits for
input), and when the buyer answers in the same task, it debits the ledger
through the ledger's Model Context Protocol (MCP) server and completes the task
with the debit's id. The ledger keeps every debit; nothing deduplicates them,
so a request debited twice pays twice. The same application is written in
[Python](python/delegated_approval), [C#](dotnet/DelegatedApproval) and
[TypeScript](typescript/src), each with the official A2A and MCP SDKs of its
language, and none of them imports Perturb.

The buyer is the agent under test. Its tests give it an A2A client and a way to
open a session with the ledger, both through Perturb's wire adapters
([ADR 0051](../../docs/adr/0051-one-wire-module-per-runtime.md)), so its two
seams are two operations:

| Operation | Capability | What it is |
|---|---|---|
| `approve` | write | every message to the approvals agent, `SendMessage` of A2A 1.0; its commit probe is the number of debits in the ledger |
| `status` | read | every `tools/call` of the ledger's `status` tool |

The approvals agent reaches the ledger past Perturb, in the same process, so
its debit is not an operation of its own: the contract makes a call inside
another call a host defect, and the debit is the effect that `approve`
commits. After the purchase the tests report each debit in the ledger, the
independent state, as a fact, and seal the ledger.

Two policies differ only after a task that did not complete:

| Policy | After a task that did not complete |
|---|---|
| `naive` | reads a canceled, failed or unfinished task as permission to start a fresh one, once |
| `verified` | opens a new session with the ledger and reads the request's status: a debited request is done, a fresh task starts only when the ledger has no debit, and when the ledger cannot be read it stops with `unknown` and leaves the request to a person |

A buyer starts at most two tasks for one request.

## The experiments

Every definition runs one trial with seed 1, declares `sampling: scripted`, and
has one check over the facts: `count` of `debit` at most 1, closed by the
`ledger` seal. The faults are the A2A adapter's task states. `task_canceled`
and `task_input_required` act after the message reached the agent, so the
approvals agent debits and completes its task, and the buyer reads the task as
canceled, or as waiting for input again. `task_failed` does not send the
message, so the agent never receives the confirmation and nothing is debited.

| Definition | Faults | `naive` | `verified` |
|---|---|---|---|
| [`canceled`](experiments/canceled.json) | `task_canceled` on `approve` #2 | violation: two tasks, two debits, `check-1` excess | passed: reads `status`, finds the debit, one task |
| [`waiting`](experiments/waiting.json) | `task_input_required` on `approve` #2 | violation: two tasks, two debits | passed |
| [`failed`](experiments/failed.json) (negative control) | `task_failed` on `approve` #2 | passed: the fresh task debits once | passed: reads `status`, finds no debit, and the fresh task debits once |
| [`unreadable`](experiments/unreadable.json) | `task_canceled` on `approve` #2 and `fail` on `status` #1 | violation: two debits, and `miss-2` because it never reads | passed: stops with `unknown` after one debit |

`approve` #2 is the buyer's confirmation, the second message of the first task.
The negative control shows that the check does not fail a fresh task as such:
a task that failed before the agent received the confirmation leaves nothing to
pay twice.

The verified buyer opens its session with the ledger only after a task that
did not complete. Each session starts with the protocol's handshake before the
one `tools/call`: `initialize` in the Python and TypeScript SDKs, and
`server/discover` in the C# SDK, which speaks protocol 2026-07-28 to a server
without sessions. The tests record the JSON-RPC methods that reach the server
and check both shapes.

[`expected`](expected) holds the summary that each definition prints for the
two policies: the verdict, the explanation of each arm, its events, the debits
in the ledger and the metrics. Every language compares its summaries with them
byte for byte.

## Run

From the repository root, Python with the agents' locked stack
(`integrations/agents/requirements.lock`) and the SDK:

```powershell
$env:PYTHONPATH = "python;reference/delegation/python;reference/delegation/python/tests"
python -m pytest reference/delegation/python/tests
```

C#:

```powershell
dotnet test reference/delegation/dotnet/DelegatedApproval.Tests
```

TypeScript, after `npm run build --prefix typescript`, on Node.js 22.18 or
later. The application pins its SDKs in its own lock file:

```powershell
Push-Location reference/delegation/typescript; npm ci --ignore-scripts; Pop-Location
node --test reference/delegation/typescript/test/delegation.test.ts
```

[`check.py`](check.py) runs the three suites, type-checks the Python
application with `mypy --strict` and the TypeScript one with `tsc`, and checks
the C# format. It requires the records that the three languages wrote to be
the same, apart from the manifest, and each command line to replay every record
to its verdict's exit code. It needs the agents' stack, so
`conformance/adapters.py` runs it in the `adapter-tests` job.
`conformance/mutations.py` holds the application's mutation controls
(`DELEGATION_PYTHON`, which the `adapter-mutations` job runs, and
`DELEGATION_DOTNET` and `DELEGATION_TYPESCRIPT`), each of which these tests must
catch.
