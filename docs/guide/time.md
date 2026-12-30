# Outages in virtual time

A rule takes down one operation. A `v3alpha1` definition can instead declare failure domains, take one down with an `outage` rule and let it come back, and run on a virtual clock, so a thirty-second outage takes milliseconds ([contract](../../spec/contract.md#outages-and-virtual-time), [ADR 0030](../adr/0030-outages-and-virtual-time.md)):

```json
{
  "apiVersion": "perturb.dev/v3alpha1",
  "name": "reconcile-through-outage",
  "target": "reconcile",
  "trials": 1,
  "seed": 37,
  "faults": [
    {"kind": "response_loss", "operation": "issue_refund", "invocation": 1},
    {"kind": "outage", "domain": "payments", "start": 2, "ms": 30000}
  ],
  "domains": {"payments": ["issue_refund", "refund_status"]},
  "checks": [
    {"kind": "min", "metric": "refunds", "limit": 1},
    {"kind": "max", "metric": "refunds", "limit": 1},
    {"kind": "require", "event": "notified"}
  ]
}
```

From the arm's second call until 30,000 virtual ms later, every call to `issue_refund` or `refund_status` fails with the injected kind `outage`; `notify` keeps working. An outage can also begin `after` a mark and end at a mark (`until`), after `limit` failed calls or when the arm's calls leave `[start, end]`. A host waits on the arm's clock instead of the real one; a `delay` advances it too:

```python
for _ in range(12):
    try:
        state = await session.read("refund_status", status)
        break
    except Injected:
        await session.clock.sleep(wait)      # virtual: returns at once
        wait = min(2 * wait, 60000)
```

```csharp
await trial.Clock.SleepAsync(wait, cancellationToken);  // trial.Clock.Now is the arm's time in ms
```

```sh
perturb run experiments/domains/reconcile.json --variant broken   # exit 1
#   trial 1 treatment: Failed check-2 (max refunds 1, observed 2)
perturb replay out/run.json
# 5 perturb outage payments 2 at 0
# 9 agent inject outage 2 call 8 stop at 0
# 27 perturb release payments 2 at 30000
# 28 agent call issue_refund 0 at 33000
```

Wait inside an operation or from the scenario's own task: a wait outside an operation from a gather member or a spawned task, or while one can still run, ends the arm as Infrastructure Error, because the times in the record would then depend on scheduling. The arm's deadline stays on the real clock, and nothing reports virtual time as latency. A domain that names an unregistered operation is refused before any arm runs. Exploration places each outage rule from each call into its domain and keeps the declared domains, so its candidates run in virtual time ([ADR 0061](../adr/0061-failures-that-last-in-the-search.md)).
