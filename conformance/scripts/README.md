# Workload scripts

The reference interpreter, [`conformance/oracle.py`](../oracle.py), runs these workloads under the definitions of [`conformance/generate.py`](../generate.py), and the three SDKs run them through their own interpreters (`python/tests/script.py`, `dotnet/Perturb.Tests/Script.cs`, `typescript/test/script.ts`). Each interpreter refuses a script outside this language rather than guess at it. The numbered rules of the [contract](../../spec/contract.md#numbered-rules) say what a run of a script records; this file says what a script means.

## A script

A JSON object with these fields, and no others:

- `name`: the target's name.
- `operations`: each operation's capability, `read`, `write` or `call`. An operation a step uses under another capability, or that is not listed, is a host defect.
- `steps`: the agent's steps, run in order in each arm.
- `metrics`: each metric's source, `{"size": "ledger"}` (how many keys the arm's ledger holds) or `{"count": "<counter>"}` (a counter's value, 0 if never counted).
- `handlers` (optional): custom kinds that the host registers, each `{"effect": "fail" | "continue", "phase"?: "admit" | "dispatch" | "response", "inside"?: [...]}`, the phase `admit` by default. `inside` holds `observe` steps, which the handler runs before it answers. A built-in kind cannot be registered. A selected custom kind that fails raises its kind as an injected fault (R-CUSTOM-3). One that continues sets the variable named after the kind to `"yes"` and leaves its injection pending until an `expose` step reports it (R-CUSTOM-4, R-CUSTOM-5).

## Steps

Each step has exactly one of these keys, and only the keys listed with it. `agent` defaults to `"agent"`.

- `{"mark": label, "agent"?}` records a mark, which an `after` rule can wait for.
- `{"note": label, "agent"?}` records a note.
- `{"read": operation, "value" | "posted", "into"?, "unchanged"?, "inside"?, "agent"?}` calls a read, which returns `value`, or `"yes"` or `"no"` as the arm's ledger holds the key `posted` or not. A selected `replace` returns its own value instead. `into` stores the result in a variable. With `"unchanged": true`, in a `perturb.dev/v3alpha1` run, a `replace` whose value equals the step's `value` raises `Unchanged`, so its injection is ineffective and the read goes on (R-CUSTOM-6); another value replaces the result as usual.
- `{"write": operation, "key", "commit": "fresh" | "never" | "unknown", "inside"?, "agent"?}` calls a write. With `fresh` it commits, adding `key` to the arm's ledger, when the ledger does not hold `key` yet; with `never` it never commits. With `unknown` the ledger holds `key` afterwards, and the host reports that it cannot tell whether the write took effect, which records `unknown`; in a `v1` run that is a host defect. Only a committed write records `commit`, and only then can a `response_loss` rule act on it.
- `{"call": operation, "inside"?, "agent"?}` calls an operation that neither reads nor writes.
- `{"observe": role, slot?: n, ..., "complete"?, "times"?, "states"?}` reports a fact of `role` (R-FACT-1 to R-FACT-9). The slots are `subject`, `value`, `revision`, `actor`, `unit` and `source`, each a 32-bit integer and 0 by default, so that a script can also state one out of range. `complete` is true by default. `times`, 1 to 64 and 1 by default, reports the same fact that many times. `"states": "anchor"` or `"states": "call"` also states that field, which only the runtime may, so it is a host defect (R-FACT-2).
- `{"spawn": task, "steps": [...]}` starts a task of `observe` steps, which waits until a step joins it. `{"join": task}` lets it run its steps to their end before the next step; a join of a task that this arm did not spawn does nothing. Each task is spawned by one step, a join names a task that some step spawns, and a script that spawns does not `wait`. A task that nothing joined when the steps end is a host defect.
- `{"set": variable, "to": value}` sets a variable.
- `{"count": counter}` adds one to a counter.
- `{"if": variable, "is": value, "then": [...], "else"?: [...]}` runs `then` when the variable equals `value`, otherwise `else`. An unset variable equals nothing.
- `{"try": [...], "catch": [...], "kind"?, "all"?}` runs `catch` when an injected fault ends `try`, storing the fault's kind in the variable `kind`. With `"all": true` it also catches a host defect, which stays latched on the arm. It never catches a stop.
- `{"gather": [[...], ...]}` runs its members as one gather (R-GATHER). Each member starts with an operation, a `wait`, or a `try` whose first step is one of those. A `gather` inside a member is a host defect.
- `{"wait": ms}` sleeps on the arm's virtual clock, a nonnegative integer of milliseconds (R-TIME-2). In an untimed definition it is a host defect. More than 4,096 waits in an arm stop it.
- `{"expose": "applied" | "ineffective"}` reports the oldest pending continuing custom injection (R-CUSTOM-5). With none pending it is a host defect.

`inside` lists the steps that an operation's action runs after it read or posted and before it returns, so before a write's `commit` or `unknown` is recorded: `observe` steps, and in a write or a call also `spawn` and `join`. An injection that stops the call before its action runs leaves them out, except a read's `replace`, whose replacement runs them. A read cannot state both `inside` and `unchanged`. A fact reported in an operation's or a handler's `inside`, or by a task spawned there and joined before the operation returns, names the operation's call (R-FACT-8); any other names none (R-FACT-9).

A script only reports facts. Which roles exist, which of them are seals and what the checks decide come from the definition.

Only `oracle.py` checks the rules for `spawn` and `join` that span a whole script, and that a slot fits 32 bits. No vector comes from a script it refuses, because `generate.py` writes them with it.

## The vectors

[`conformance/oracle.json`](../oracle.json) holds one case for each script and definition. Each case has these fields:

- `name`, `script` (a file name here without `.json`) and `definition`.
- `expected`: the `verdict` and `results` a run must record.
- `accepts`: the rules the run reaches.
- `rejects`: the rules whose mutant records another run.
- `forgeries`: for some of those rules, the mutant's record, which every reader must refuse.

A result keeps `trial`, `arm`, `outcome`, `issues`, `metrics` and `events`, and under a definition that declares `facts` also `facts` and `decisions`, both empty when the arm ended without a decision (R-FACT-1). Each event is a list, in the record's order:

1. `kind`, `name`, `agent` and `rule`;
2. then `call` when the event has one;
3. then `stop` and `exposure` for an injection that records them;
4. then `["time", t]` in a timed arm;
5. last, `"gather"` when the call ran in a gather of two or more members.

For example, `["inject", "replace", "agent", 2, 1, true, "applied"]` is rule 2's replacement on call 1, which stopped the call and was applied.

Each fact is a list: `role`, `subject`, `value`, `revision`, `actor`, `unit`, `source`, `complete`, `anchor` and `call`. Each decision is a list: `passed`, null when it is unknown, then `reason`, `fact` and `reference`. There is one decision for each `count`, `permits` and `reconciled` check, in check order.

For example, `["hold", 2, 0, 0, 1, 0, 0, true, 1, 0]` is a complete `hold` of subject 2 by actor 1, reported after one event and outside every operation. `[false, "excess", 9, 2]` is a failed `count`: fact 9 took its group above `max`, and fact 2 is that group's first.

## Search vectors

[`search-oracle.json`](../search-oracle.json) uses the same scripts with the
[search interpreter](../search_oracle.py) and the native SDKs. Generate this
file alone with `python conformance/generate.py --search`. `--check` without
`--search` checks both files.

- `name`, `definition` and `script` identify a search. The definition names
  the registered target, so two scripts can implement the broken and fixed
  variants of the same target. `second`, when present, selects another
  script in trial two of the baseline and of every candidate, in both arms.
  It uses the first script's registrations. Every arm has fresh state.
  Cases with custom handlers use one script and run serially. The parallel
  cases create a separate script interpreter for each arm.
- `options` supplies `variant`, `depth`, `budget`, `work`, `alone` and
  `parallel` when not using their defaults. `stop` asks the host to stop
  after that many commitments, 0 before control. With budget one, `stopPoll`
  stops on that poll after the first commitment, counting the poll on entry
  to the drain as one. `limit` lowers the search's byte bound for the test.
  `resume` names a previous case whose `expected` record the reader verifies
  before continuing. Neither `parallel` nor `resume` is a recorded field.
- `expected` is the decoded `explore.json`, with full rows and only the
  environment-specific `perturb.*` entries left out of `manifest`. The
  test host's `workload` entry names the first script. `arms`, for serial
  searches, counts actual script invocations, excluding those of a saved
  search. A stopped control that never started the script does not count.
- `accepts`, `rejects` and `forgeries` have the meanings above for the
  search rules. Each forgery is a whole search document. A test verifies
  the unedited document as a positive control before demanding refusal.
