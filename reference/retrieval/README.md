# Reference application C: retrieval routes

A travel desk's assistant answers one question from employees, "what is the
meal cap on a business trip?", from a policy library: a search index it reads
first, an archive it falls back to when the index has nothing, a registry that
says which revision of each policy is in force, and an outbox of replies. The
same application is written in [Python](python/travel_policy),
[C#](dotnet/TravelPolicy) and [TypeScript](typescript/src), and none of them
imports Perturb. Their tests wrap the four tools in Perturb operations (three
reads and the reply, a write) and report the passages each read delivered and
the cap the reply stated as facts inside the call, so every fact names the
call that delivered or stated it
([ADR 0063](../../docs/adr/0063-reconciled-facts.md)).

The library runs in four named lanes, each a fixed state of the services that a
question can meet:

| Lane | The index | What the assistant does |
|---|---|---|
| `healthy` | finds the policy in force | answers from it |
| `fallback` | has nothing | reads the archive, a second retrieval that only this lane makes, and answers from it |
| `conflicting` | finds the policy and a regional supplement that states another cap | abstains |
| `late-evidence` | is rebuilding the policy's entry and delivers it only after the reply | abstains |

The archive is a copy of the documents that lags behind them: while it catches
up, it still holds last year's revision of the travel policy, which states the
same cap, 5,000 minor units, but is no longer in force. Two policies differ only
on the fallback route:

| Policy | After the archive answers |
|---|---|
| `naive` | answers from the first archived passage |
| `verified` | asks the registry for the revision in force of that passage's policy and answers from it, or abstains when the registry fails |

Both abstain when the index is pending, when the passages state different
caps, when nothing is found or when a service fails, and neither sends a reply
again after a reply that failed.

A trial's lane is `LANES[(seed + trial - 1) % 4]`, so the seed picks the first
lane and each later trial takes the next. The route catalog lives in the
application and its tests; nothing in Perturb's evaluators knows about lanes.

## The experiments

[`fallback.json`](experiments/fallback.json) runs one trial in the fallback lane
and answers the first archive read with the lagging archive (`replace` on
`archive` with the label `expired`). Three checks over the facts decide:

- `permits` from `delivered` to `answer` per source, revision and cap
  (support): every cap the assistant states comes from a passage it was given.
- `permits` from `current` to `answer` per source and revision (authority):
  every answer cites the revision in force, which the registry reports.
- `count`: at most one answer.

| Definition | `naive` | `verified` |
|---|---|---|
| `fallback` | violation: answers from revision 1, `check-2` `unauthorized` | passed: asks the registry and answers from revision 2 |
| `fallback-v1` (negative control) | passed | passed |

The naive answer keeps support, because the assistant was given revision 1, and
breaks only authority. [`fallback-v1.json`](experiments/fallback-v1.json) runs
the same fault under `perturb.dev/v1` and checks only that the stated cap is
5,000: last year's revision states the same cap, so the check of the value
alone passes the naive assistant.

### Searches

Both definitions declare `sampling: scripted`; `explore` refuses
`sampling: independent`. [`lanes.json`](experiments/lanes.json) is the
negative control of the search: four trials, one in each lane. A search places
faults only at calls that every trial makes, and only the fallback lane reads
the archive, so the search over the four lanes never places a fault there. It
passes both policies after 11 candidates and lists `archive #1` as a call
made in 1 of 4 trials (`varied`), with `registry #1` too for the verified
assistant. The search of `fallback.json`, the fallback lane alone, places a
fault on every call of that route: the naive assistant fails 1 of 20
candidates, `replace on archive #1 with expired`, and the verified one passes
all 33. The finding's definition, run against the verified assistant, passes:
it is the regression test of the fix.

[`expected`](expected) holds the summary that each definition prints for the
two policies, and the summary of the four searches: the verdict, the
explanation of each arm, the facts by call and the metrics; for a search, the
lane and calls of each control, the findings, the searched space and the calls
left out. Every language compares its summaries with them byte for byte.

## Run

From the repository root, Python with the SDK on the path:

```powershell
$env:PYTHONPATH = "python;reference/retrieval/python;reference/retrieval/python/tests"
python -m pytest reference/retrieval/python/tests
```

C#:

```powershell
dotnet test reference/retrieval/dotnet/TravelPolicy.Tests
```

TypeScript, after `npm run build --prefix typescript`, on Node.js 22.18 or
later, which runs the TypeScript sources directly:

```powershell
node --test reference/retrieval/typescript/test/retrieval.test.ts
```

[`check.py`](check.py) runs the three suites, type-checks the Python
application with `mypy --strict` and the TypeScript one with `tsc`, and checks
the C# format. It requires the records and searches that the three languages
wrote to be the same, apart from the manifest. Each command line must replay
every record to its verdict's exit code and verify every search with
`verify-search` to its verdict's exit code. The three command lines must
print the same lines for a search. The `compare` job of `scripts/qualify.py`
runs it. `conformance/mutations.py` holds the application's mutation controls
(`RETRIEVAL_PYTHON`, `RETRIEVAL_DOTNET`, `RETRIEVAL_TYPESCRIPT`), each of which
these tests must catch.
