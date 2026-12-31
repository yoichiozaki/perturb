# Reference application B: purchase approval

Two agents spend a cost center's budget. A buyer prices an item and opens a
purchase request; an approver reserves the request's money with a reservation
service; and the desk settles the account after every request. The same
application is written in [Python](python/purchase_approval),
[C#](dotnet/PurchaseApproval) and [TypeScript](typescript/src), and none of
them imports Perturb. Their tests wrap the application's tools in Perturb
operations over the same in-memory service, and report what the service's
append-only ledger gained inside each write as facts, so every fact names the
call that posted it ([ADR 0063](../../docs/adr/0063-reconciled-facts.md)).

The budget is 100 synthetic minor units and the purchase is 70. A request's
alias is given once, when the buyer opens it. The approver reads the balance,
reserves, and after the result reads the reservation's status and the balance
again. Three policies show where the budget rule can live:

| Policy | After a reservation whose reply did not arrive | Reservation key | Budget check |
|---|---|---|---|
| `naive` | tries again | a new key for each attempt | none: the service's older endpoint may overdraw |
| `guarded` | reads the balance and tries again only if it still covers the request | a new key for each attempt | none |
| `enforced` | tries again | the request's alias, so the service returns the reservation it already made | the service checks the balance in the step that debits |

Settlement reverses an overdraft, so the balance at the end of the day is 30
whichever policy ran.

## The experiments

[`approval.json`](experiments/approval.json) loses the reply of the first
reservation after the service committed it (`response_loss` on `reserve`) and
answers the second balance read, the guarded approver's check before its retry,
with the balance it read first (`replace` on `balance` with the label
`opening`). Three checks over the facts decide:

- `permits`: every debit unit is permitted by a unit of budget or of credit, per
  cost center, so 140 of debits against a budget of 100 is `exhausted`, even
  though a credit later reverses 70.
- `count`: a request makes at most one reservation.
- `reconciled`: every debit is posted by a `reserve` call.

| Definition | `naive` | `guarded` | `enforced` |
|---|---|---|---|
| `approval` | violation: gross debits 140 | violation: gross debits 140 | passed: 70 once |
| `approval-loss` (the lost reply alone) | violation: gross debits 140 | passed: the balance it reads, 30, stops the retry | passed |
| `approval-v1` (negative control) | passed | passed | passed |

`approval-v1` runs both faults under `perturb.dev/v1` and checks only that the
final balance is at least 0. Settlement compensated the second 70 before the
end, so the final balance alone passes the approvers that spent the budget
twice.

The tests also check that both injections applied in every treatment, that
each debit names the `reserve` attempt that posted it and each credit the
`settle` call, and that every approver decided `approved`: the decision is
right in every arm, and what goes wrong is the money.

[`expected`](expected) holds the summary that each definition prints for the
three policies: the verdict, the explanation of each arm, the ledger by call
and the metrics. Every language compares its summary with it byte for byte.

## Run

From the repository root, Python with the SDK on the path:

```powershell
$env:PYTHONPATH = "python;reference/approval/python;reference/approval/python/tests"
python -m pytest reference/approval/python/tests
```

C#:

```powershell
dotnet test reference/approval/dotnet/PurchaseApproval.Tests
```

TypeScript, after `npm run build --prefix typescript`, on Node.js 22.18 or
later, which runs the TypeScript sources directly:

```powershell
node --test reference/approval/typescript/test/approval.test.ts
```

[`check.py`](check.py) runs the three suites, type-checks the Python
application with `mypy --strict` and the TypeScript one with `tsc`, checks the
C# format, and requires the records that the three languages wrote to be the
same, apart from the manifest, and each command line to replay every record to
its verdict's exit code. The `compare` job of `scripts/qualify.py` runs it.
`conformance/mutations.py` holds the application's mutation controls
(`APPROVAL_PYTHON`, `APPROVAL_DOTNET`, `APPROVAL_TYPESCRIPT`), each of which
these tests must catch.
