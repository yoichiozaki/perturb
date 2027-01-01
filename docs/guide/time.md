# Outages in virtual time

A rule takes down one operation. A `v3` definition can instead declare failure domains, take one down with an `outage` rule and let it come back, and run on a virtual clock, so a thirty-second outage takes milliseconds ([contract](../../spec/contract.md#outages-and-virtual-time), [ADR 0030](../adr/0030-outages-and-virtual-time.md)):

```json
{
  "apiVersion": "perturb.dev/v3",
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
  ],
  "sampling": "scripted"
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

Wait inside an operation, from the scenario's own task or from a gather member: a wait outside an operation from a spawned task, or while one can still run, ends the arm as Infrastructure Error, because the times in the record would then depend on scheduling. The arm's deadline stays on the real clock, and nothing reports virtual time as latency. A domain that names an unregistered operation is refused before any arm runs. Exploration places each outage rule from each call into its domain and keeps the declared domains, so its candidates run in virtual time ([ADR 0061](../adr/0061-failures-that-last-in-the-search.md)).

## Concurrent workers

With `domains`, the members of one gather share the clock ([contract](../../spec/contract.md#virtual-time-for-gather-members), [ADR 0065](../adr/0065-virtual-time-for-gather-members.md)). A member that waits, or whose call a `delay` holds, sleeps while the others run; when every member waits, the clock moves to the earliest wake-up and that member goes on. A stalled write therefore lets a standby take over in the same virtual timeline:

```python
async def worker(name: str, wait: int) -> None:
    if wait:
        await session.clock.sleep(wait)    # the standby sleeps; the other worker runs
    token = await session.write("acquire", grant, agent=name)
    ...
    await session.write("issue_refund", post, agent=name)

await session.gather(lambda: worker("worker-1", 0), lambda: worker("worker-2", 12_000))
```

```sh
perturb run experiments/domains/lease-expiry.json --variant broken   # exit 1
#   trial 1 treatment: Failed check-1 (count refund per subject max 1: excess at fact 2 (refund), after fact 1 (refund)) check-3 (max refunds 1, observed 2)
perturb replay out/run.json
# 4 worker-1 call issue_refund 0 gather at 0
# 5 worker-1 inject delay 1 call 4 at 0
# 6 worker-2 call acquire 0 gather at 12000
# 10 worker-2 commit issue_refund 0 call 9 at 12000
# 12 worker-1 commit issue_refund 0 call 4 at 15000
```

[`lease-expiry.json`](../../experiments/domains/lease-expiry.json) delays worker 1's refund by 15,000 ms, past its 10,000 ms lease. Worker 2 wakes at 12,000, takes the lease and refunds; worker 1's refund lands at 15,000. A ledger that ignores the lease's fencing token posts two refunds; one that refuses a stale token passes. With a 5,000 ms stall ([`lease-short.json`](../../experiments/domains/lease-short.json)) both pass, so the definition tests the takeover and nothing else.

Spawned tasks do not share the clock: Perturb cannot tell when the task that spawned them waits for them, so their waits outside operations stay refused, and so does a member's wait while one can run. A wait inside an operation that would pass a sleeping member's wake-up is a host defect. More than 4,096 waits in one arm stop it.
