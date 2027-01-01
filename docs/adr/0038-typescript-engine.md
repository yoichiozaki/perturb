# 0038 - A third native engine: TypeScript

**Accepted.** Perturb gains a native TypeScript engine in `typescript/`, beside
the Python and C# ones, under the rules of [ADR 0001](0001-runtime.md): its own
implementation of the language-neutral contract, no bridge to another runtime,
and the same conformance vectors as the other two. It ships in slices. The
first holds the experiment model, the engine and the record reader; every
feature that a later slice adds is refused with an error that names the
roadmap, never ignored.

## Context

Many agents run on Node.js: the OpenAI and Azure OpenAI SDKs, the Model Context
Protocol SDK, the Agent2Agent SDK and several agent frameworks are written in
TypeScript first. A team that builds such an agent could only test it with
Perturb by moving the agent behind an HTTP boundary that a Python or C# host
drives, which loses native cancellation, the stack and the commit evidence that
`session.write` gives. ADR 0001 rejected a shared native core and a sidecar for
the same reasons, so a third language gets a third engine.

A third engine is a third chance for a rule to drift. The reference interpreter
([ADR 0029](0029-reference-interpreter.md)) already computes every numbered
rule without any SDK, so a new engine can be held to it from its first commit,
and a slice is done only when its vectors pass.

## Decision

- **Package.** `typescript/` is the npm package `perturb-agents` (the name the
  2.0 roadmap reserves for Python, [#41](https://github.com/yoichiozaki/perturb/issues/41)),
  an ES module for Node.js 22 or later. It stays `private` until the owner
  reserves the name and sets up provenance. It has no runtime dependency; it
  builds with exactly the TypeScript compiler and the Node.js types that its
  lock file pins, and `npm ci --ignore-scripts` installs them, so no package
  runs code at install time.
- **Layers.** `model.ts` holds the definitions, the strict JSON decoder and the
  validators and imports nothing of the engine; `engine.ts` holds sessions,
  scheduling and runs and imports the model; `reader.ts` verifies records and
  imports both; `index.ts` names each export. `conformance/fitness.py` checks
  the layers, the dependency rules and the lock file, and snapshots the
  compiled declarations of every export into `conformance/api.json`, so a
  changed signature needs the same review as in the other SDKs.
- **Semantics by vector.** The engine runs the shared vectors as data: the
  reference interpreter's cases and forgeries (`oracle.json`) and its sampled
  sweep, `attempts.json`, `fault-pairs.json`, `commit-binding.json`, the
  frozen `v1alpha1` and `v1` corpus, `assurance.json`, `phases.json`, and the
  definitions of `sampling.json` and `relations.json`.
  `conformance/generate.py` runs the TypeScript oracle suite beside the other
  two, so the 10,000-case sweep in every full qualification covers three
  engines.
- **Cancellation.** JavaScript cannot cancel a promise, and no exception
  escapes a catch-all. A stop is latched: `session.stop()` throws
  `ExperimentStopped`, and the session raises it again when the arm finishes,
  so a framework that swallows it cannot turn an aborted arm into a pass. A
  deadline or the caller's `AbortSignal` rejects every wait the engine owns
  (gather turns, the operation lock, deferral delays) and aborts
  `session.signal`, which host code passes to its own I/O; after a one-second
  grace the arm is abandoned and reported as Aborted, as in the other SDKs.
  Caller cancellation rejects `run` with the signal's reason.
- **Determinism.** One module-level `AsyncLocalStorage` maps each session to
  its scope: the arm, the gather member and whether the code runs in a spawned
  child. Sessions stay independent because each reads only its own entry, and
  the storage is not created per session: before Node.js 24 every storage ever
  created slows each later asynchronous step, so one per session made a long
  sweep quadratic. Gather members start in
  index order and take turns at each operation exactly as the reference does
  (R-GATHER-1 to R-GATHER-3), so a record is byte-identical to Python's and
  C#'s for the same definition and seed.
- **Strict input.** The decoder refuses duplicate keys, a byte order mark,
  non-finite numbers, integers beyond ±(2^53 − 1), trailing data and nesting
  deeper than 512, and keeps a number with a fraction or an exponent distinct
  from an integer, as the other readers do. Every integer the contract allows
  is far smaller, so the bound refuses only forgeries: a larger literal would
  round, or become `Infinity`, which `JSON.stringify` writes as `null`.
  `__proto__` is an ordinary key. Manifest values pass the same credential
  checks.

## Slice 1

Supported: `perturb.dev/v1alpha1`, `v1` and `v3alpha1` definitions and records
without facts, profiles, domains or timed events; the built-in faults except
`outage`; the `committed`, `agrees`, `changed`, `max`, `min`, `require`,
`before`, `within` and `evaluator` checks; custom fault kinds; phases and
interventions; `sampling`, `tolerance` and `confidence` with the recorded
assurance; `spawn`, `gather`, `read`, `call`, `write`, `mark`, `note` and
`expose`.

Refused until a later slice: facts and the `count` and `permits` checks,
profiles and `attested` checks, failure domains, `outage` and the virtual
clock, the adapter port and `instrument`, exploration, the command line,
`compare`, and the adapters. Each refusal is a `ValidationError` or an error
that names the TypeScript track of the roadmap.

## Slice 2

- **Command line.** `src/cli.ts` is the package's `perturb` command with
  `validate`, `run`, `replay` and `report`, the options of the Python command
  line (`--variant`, `--dry-run`, `--stop-file`, `--manifest`, `--seed`,
  `--out`) and its exit codes. Arguments are read as the Python command line
  reads them: an option given twice is refused, except `--manifest`, and
  `--seed` takes only a decimal integer. `init`, `compare`, `pool`, `explore`,
  `verify-search` and `semantic` are refused with exit 2 and a message that
  names the roadmap.
- **Built-in targets.** `src/targets.ts` ports the simulations of
  `perturb.scenarios` that need no facts or domains: `refund`, `rag`,
  `grounded-policy`, `finance`, `team`, `cart`, `inflight`, `inflight-retry`
  and `outage`. The outage target's stand-in model misreads a trial when the
  first four bytes of SHA-256 of `outage:{seed}:{number}`, read big-endian,
  are a multiple of ten, as in Python and C#. `stock`, `reconcile` and the
  versioned targets are refused until slice 3.
- **Files as Python writes them.** `src/report.ts` writes `run.json`,
  `stats.json`, `junit.xml` and `report.html`. Its JSON writer copies Python's
  `json.dumps`: a float in Python's `repr` (`1.0`, `1e-05`, `1e+16`), every
  character outside printable ASCII as a lowercase `\uXXXX` escape, and
  Python's separators, so the bytes match rather than only the parsed values.
  Like Python's text mode, it writes each file, and the command line prints
  each line, with the platform's line endings, so on one platform the files
  are Python's bytes apart from the manifest; `compare.py` checks them.
  The Wilson interval uses the same z constant and steps and agrees to the last
  digit. The HTML template is the Python package's `report.html`, which the
  build copies next to the compiled module, as the C# build embeds it.
- **Layers.** `targets` and `report` import the model and the engine; `cli`
  imports every layer; `conformance/fitness.py` checks the graph and adds the
  new exports to `conformance/api.json`.
- **Three command lines.** `conformance/compare.py` runs every definition that
  TypeScript supports in the Python, C# and TypeScript command lines, requires
  the same records and statistics, and replays each runtime's records on the
  other two. Pools, comparisons, explorations, facts, profiles and domains
  stay between Python and C# until their slice.
- **Mutation controls.** `conformance/mutations.py --part typescript` applies
  18 wrong rules, one at a time, to a scratch copy of the package, which must
  still build and must fail its suite. The package compiles with
  `noUnusedLocals` and `noUnusedParameters`, so each mutant keeps the symbol
  it disables referenced. The CI's `compare` job runs them after
  `compare.py`.

## Slice 3a: facts

- **Facts and the fact checks.** `src/obligations.ts` ports
  `perturb.obligations`: `Fact`, `Decision`, the admission rules and the two
  closed operators, `count` and `permits` ([ADR 0026](0026-facts-and-obligations.md)).
  The model parses a `v3alpha1` definition's `facts` declarations and its
  `count` and `permits` checks and binds them as the other two do; earlier
  versions refuse them. `session.observe(fact)` reports a fact, and the record
  anchors it after the events recorded so far. A fact the definition does not
  allow ends the arm as Infrastructure Error even when the host swallows the
  error, and a definition without declarations records none. A row that ended
  without a decision keeps no facts, as it keeps no metrics.
- **Reader.** Each recorded fact is admitted as the runtime admits it, with
  anchors that never decrease or pass the row's events; a terminal row with
  facts is refused; every decision is recomputed from the facts and must match
  the recorded one, and the verdict is then recomputed with those decisions.
- **Target and text.** `stock` joins the built-in targets. The explanation of
  a failed fact check names the rule and the facts it decided at (`permits hold
  by unit, release per subject, closed by ledger: exhausted at fact 3 (hold),
  after fact 2 (hold)`), and `replay` prints each fact and decision, as the
  Python command line does.
- **`--seed`.** The command line used to rebuild the experiment field by field
  to change its seed, so a new field could be dropped without an error. The
  model now copies itself (`withSeed`, internal), and the command line calls
  it.
- **Layers.** `obligations` imports only the model; the engine, reader,
  targets, report and command line import it. `index.ts` exports `Fact`,
  `Decision`, `Declaration`, `FactSlots`, `FactCheckFields` and `Slot`.
- **Three command lines.** `verify_facts` in `conformance/compare.py` runs the
  `stock` runs of `facts.json`, their replays and dry runs, and its forgeries in
  the three command lines; its exploration stays between Python and C# until
  slice 4.

## Slice 3b: domains, outages and the virtual clock

- **Model.** A `v3alpha1` definition declares `domains`, 1 to 8 labels for 1 to
  16 operations each, and `outage` faults that take one down
  ([ADR 0030](0030-outages-and-virtual-time.md)). An outage has no
  operation and no chance; it begins once its `start` call and its `after`
  mark are reached and lasts until its `until` mark, `ms` virtual
  milliseconds, `limit` failed calls or its `end` call. The canonical form puts
  `domains` last; `timed` is true when a definition declares domains, and
  binding refuses a domain member that is not a registered operation.
- **Engine.** `Schedule` keeps the arm's clock and the outages that are down,
  and returns each transition in the order it is recorded: at the start of the
  arm, after a mark and before a call, a call into a down domain fails at once
  with an `outage` injection, and the outage's last failed call releases it.
  `session.clock` is a `Clock` whose `now` and `sleep(ms)` advance the arm's
  virtual time and record each timed release on the way; a wait outside an
  operation from a gather member or spawned task, or beside one that can
  still run, is a host defect, and a wait past 86,400,000 ms stops the arm. A
  delay advances the clock too; with domains it does not wait in real time
  but yields to the event loop (`setImmediate`, as `asyncio.sleep(0)` does),
  so the real deadline still fires. Every event of a timed record keeps its
  `time`. A transition alone never applies a deferral: it counts through the
  mark or call that caused it.
- **Reader.** It replays every transition and refuses one that is missing,
  late, early, out of order or attributed to the wrong rule, domain or agent;
  time that runs backwards or passes before a call's injections; a delay that
  advances the clock by less than its duration; and a completed arm that ends
  before the transitions it owes.
- **Target and text.** `reconcile` joins the built-in targets. The dry run
  describes each outage and the virtual clock, `replay` appends `at T` to each
  event of a timed record, and the explanation of a missed outage names its
  domain.
- **Three command lines.** `verify_outage` runs both definitions in
  `experiments/domains`, the runs of `outage.json`, their replays and dry
  runs, and its forgeries in the three command lines; its exploration stays
  between Python and C# until slice 4.
- **Order of entries.** JavaScript lists an object's keys that look like
  array indices first. Python checks a mapping in the order the file writes
  it, so the decoder records each object's keys as written and the checks of
  domains, manifests and metrics iterate in that order; `--manifest` pairs
  keep the order given. The first entry refused, and so the message, is then
  Python's.

## Slice 3c: semantic profiles

- **Model.** A `v3alpha1` definition names `profile`, a profile and one of
  its cases ([ADR 0028](0028-semantic-profiles.md)). The profile fixes the
  target, the one fault that delivers the case and its `attested` checks in
  order; the definition declares no facts of its own, and `sampling` cannot be
  `independent`. The canonical form puts `profile` after `apiVersion`. A host
  registers exactly the profile's operations.
- **Evaluators.** `src/semantic_refund.ts`, `semantic_policy.ts`,
  `semantic_authority.ts` and `semantic_proposal.ts` port the four profiles'
  pure checks, and `src/semantics.ts` their evaluator: it checks each fact,
  requires the case to be delivered at the profile's first call, binds each
  profile's evidence to its operations (policy evidence to the selected
  search, an authority plan to the selected handoff and each dispatch,
  posting and review to its call, a complete authority ledger to its commits,
  refund availability to the status read and then each reconciliation), and
  overrides a passed posting check that no single commit supports
  (`post-count`). The registry is filled when the package loads; a host can
  neither add nor replace a profile.
- **Engine.** A treatment's attested checks are decided over its facts, the
  facts of the same trial's control and its events. `new Tape(session)`
  reports each fact to the arm's row, as `session.observe` does, so a
  host that takes a tape serves any profile. A fact the profile refuses, or
  evidence that does not bind, ends the arm as Infrastructure Error.
- **Reader.** It refuses a row that calls an operation outside the profile,
  pairs each treatment with the control before it, and recomputes every
  decision with the profile's evaluator; a refusal of the evaluator refuses
  the record.
- **Targets and text.** `refund.v1`, `policy.v1` and `authority.v1` run their
  simulations; `proposal.v1` has none and needs a host. The explanation of a
  failed attested check names the profile, the check and the facts it decided
  at.
- **Not ported.** The `perturb.dev/v2` envelope (`SemanticPlan`, `SemanticRun`
  and the `semantic` command), which ADR 0028 plans to retire at the release
  candidate: every one of its cases runs as a profile definition. Slice 7
  ported it.
- **Three command lines.** `verify_profiles` runs the runs of `profiles.json`,
  their replays and dry runs, the 65 shared cases and the forgeries in the
  three command lines; its exploration, pools and comparisons stay between
  Python and C# until slices 4 and 6.

## Slice 4a: exploration and the port

- **Port.** `new Port(session)` is what an adapter outside the core imports
  ([ADR 0024](0024-port.md)): `read`, `call` and `write` with the
  kinds the adapter `offers` at that call, `defect`, `expose`, `note` and the
  registered `operations`. Offers are a collection of kind names; a string is
  a defect that ends the arm, and a kind no intervention is registered for is
  dropped at the call, because the adapter cannot apply it in this
  experiment. `session.instrument(name, fn)` wraps a function as a call.
- **Facts.** The engine keeps, for each call event of an arm, whether it was a
  member of a gather with another member, whether it committed and which
  registered kinds were offered there. Python and C# keep the same facts;
  only the record's `gather` field and `commit` events show the first two, so
  a reader rebuilds them from events and takes offers from the listed calls.
- **Search.** `src/exploration.ts` ports `exploration.py` ([ADR
  0009](0009-fault-exploration.md) to [ADR 0012](0012-exploring-cuts-and-orders.md)
  and [ADR 0025](0025-search-boundary.md)): the effects
  in the same order (the signals, `defer`, the offered custom kinds, then each
  other effect of the definition, never an outage), the sites that every arm
  made after its last injection, the frontiers in first-in-first-out order,
  the skipped supersets of a finding, the budget, `stop`, the caller's
  `AbortSignal`, and the boundary with its omitted counts. A fault set is keyed
  by every field of its faults. It refuses `independent` sampling and
  profiles with the messages of the other SDKs.
- **Reader and writer.** `readExploration` replays a `v3alpha1` search from
  its document and refuses it unless the candidates, boundary, completeness,
  verdict and findings are the ones the search proposes; it compares the
  rebuilt document with the canonical text, so `9.0` or `true` is not a count.
  `reportExploration` writes `finding-N.json`, `explore.html` (Python's
  template, copied by the build) and `explore.json` byte for byte as Python
  does, refuses a folder that holds a run or a pool, and removes stale
  findings.
- **Command line.** `perturb explore PATH [--variant] [--depth N] [--budget N]
  [--out DIR]` and `perturb verify-search PATH` print Python's lines and exit
  by the verdict.
- **Three command lines.** Every exploration in `conformance/compare.py`
  runs in the three command lines and must write the same bytes; each reader
  verifies another writer's search; all three refuse every forgery in
  `boundary.json`, an exploration of independent trials or of a profile, and
  a search record that claims either.

## Slice 5a: model faults over fetch

- **Adapter.** `src/fetch.ts`, the package subpath `perturb-agents/fetch`,
  ports `transport.py` without the proposal swap: `faultFetch(session, inner,
  options)` returns a `fetch` for any client that takes one, `INTERVENTIONS`
  holds the eight kinds with their phases, and `STATUS` the failing statuses.
  Each Python adapter module has its own `INTERVENTIONS`, so each TypeScript
  adapter is a subpath, not an export of the root.
- **The request in flight.** Python hands its handlers the request through a
  ContextVar and C# through an AsyncLocal. A second AsyncLocalStorage would
  bring back the Node.js 22 slowdown that slice 1's fitness rule forbids, so
  the engine's one storage now carries, beside every session's scope, the
  object an adapter passes to the internal `carrying`. Handlers read it with
  `carried()`. `carrying` keeps the caller's scopes, so a request made in a
  gather member is that member's call.
- **JSON as Python reads it.** The rewrites parse with the source text that
  Node.js 22 gives `JSON.parse`'s reviver and keep every number that is not a
  safe integer as `JSON.rawJSON`, so `1.0` and integers beyond 2^53 are
  written back as received. Keys compare as Python's dict compares them: 1,
  1.0 and true are one key, and an object or array where Python hashes a
  value is a body the API never writes. Text is cut by code points.
- **What fetch changes.** fetch has already decoded the body, so `cut` keeps
  half of the decoded bytes and a rewrite drops `content-length`,
  `content-encoding` and `transfer-encoding`. fetch builds no response with a
  body for 101, 103, 204, 205 or 304, so `cut` rejects those at once with the
  closed connection's `TypeError`. `timeout` rejects with the `DOMException`
  named `TimeoutError`. An abort of the request's own signal leaves the
  effect's exposure unknown and is not noted, as in the other two.
- **A lost connection is `fetch`'s own (amended for #89).** When a connection
  closes, `fetch` gives a `TypeError` in its own words, `fetch failed` before
  the answer and `terminated` in the middle of a body. Its `cause` is the
  socket's error, with the code `UND_ERR_SOCKET`. `cut` here, and
  `response_loss` in slices 5b and 5c, gave a `TypeError` in Perturb's words
  and without a cause. A client may decide by either whether to send a request
  again: the Vercel AI SDK reads the code, and LangChain the words. Both gave up
  offline where they retry in production. `disconnected` in the wire module
  ([ADR 0051](0051-one-wire-module-per-runtime.md)) now builds the error for
  the three adapters, and the words of its cause say what Perturb did. Their
  tests compare it with the error of a local server that closes its connection.
- **Tests through the real SDK.** The OpenAI SDK for Node.js, a development
  dependency that no source imports, drives the adapter as `openai` and
  OpenAI .NET drive the other two. The suite skips the SDK's backoff wait
  before a retry, not the retry. The SDK reads a whole body after its retry
  loop, so unlike the Python one it does not retry a cut body that is not
  streamed; a test states the difference.

## Slice 5b: the MCP wire adapter

- **Adapter.** `src/mcp.ts`, the package subpath `perturb-agents/mcp`, ports
  `perturb.adapters.mcp`: `operations(tools, registered)` derives read and
  write from a server's tool list, `INTERVENTIONS` enables `session_lost`, and
  `wireFetch(session, inner, { commits, fixtures, agent })` returns the
  `fetch` that a Streamable HTTP client takes, the official SDK's
  `StreamableHTTPClientTransport` among them. It observes `tools/call` on the
  HTTP traffic, so the client's own transport, session and errors run, and it
  needs no MCP package.
- **A body as Python reads it.** `JSON.parse` of the text that `TextDecoder`
  gives would accept what the other two refuse: it replaces bytes that are not
  UTF-8, joins an escaped high surrogate with the replacement that follows it,
  and hides the earlier values of a repeated property. The adapter decodes as
  Python's `surrogateescape` does and reads with a port of Python's JSON
  scanner. It keeps the last value of a repeated property in the place of its
  first, counts the hidden values toward the depth of 64 and the writing, and
  gives a fixture an integer beyond 2^53 as `JSON.rawJSON`.
- **The endpoint as Python computes it.** A port of Python 3.12's `urlsplit`
  and the adapter's steps (ADR 0035): the path normalized, a numeric host read
  as .NET's `Uri` reads it, an IPv6 address written canonically. httpx sends a
  host name in its ASCII form, but a `fetch` gets the URL as the caller wrote
  it, so a name outside ASCII is converted with `domainToASCII`.
- **What fetch changes.** A tool call's response is read whole before a
  write's probe runs; `content-length`, `content-encoding` and
  `transfer-encoding` are dropped, and 204, 205 and 304 keep no body. `timeout`
  rejects with the `DOMException` named `TimeoutError`, `response_loss` with
  the `TypeError` of a closed connection, and `fail` answers 500.
- **Tests through the real SDK.** The official MCP TypeScript SDK, a
  development dependency that no source imports, drives the adapter through
  its client and its web-standard server transport. Its declarations name
  the DOM's global `HeadersInit`, which `@types/node` does not declare, so
  `test/globals.d.ts` declares it from `Headers`' constructor; the compiler
  still checks every declaration file.

## Slice 5c: the A2A wire adapter

- **Adapter.** `src/a2a.ts`, the package subpath `perturb-agents/a2a`, ports
  `perturb.adapters.a2a`: `INTERVENTIONS` enables `task_failed` and
  `task_failed_after_commit`, and `wireFetch(session, inner, { agents,
  commits, fixtures, agent })` returns the `fetch` that an A2A client takes,
  the A2A JavaScript SDK's `JsonRpcTransportFactory({ fetchImpl })` among
  them. It reads the JSON-RPC binding of protocol 1.0 and needs no A2A
  package.
- **No shared module.** The adapters import nothing from each other, which
  fitness enforces, so `a2a.ts` repeats the MCP adapter's endpoint steps, its
  body reading, its whole read and its JSON reader. Its suite ports the MCP
  suite's tables for them, so a wrong rule in either copy fails that copy's
  own suite.
- **An agent's URL as the other two check it.** Its host must be written in
  ASCII without an IPv6 zone, and the URL may hold no space or control
  character, which .NET's `Uri` would trim or escape. A request's host outside
  ASCII is compared in its ASCII form.
- **A float that is whole.** JavaScript has one number type, but Python reads
  `historyLength: 1.0` as a float, which is no integer, and passes the request
  to the agent. The reader records, per object, the properties whose last
  value was written with a fraction or an exponent.
- **The agent's answer as Python reads it.** `Response.text()` in Node.js
  strips every leading byte order mark, where Python's `utf-8-sig` strips
  one, so the adapter decodes the bytes with `TextDecoder`, which strips one
  and replaces what is not UTF-8 as Python does.
- **Tests through the real SDK.** `@a2a-js/sdk` 1.3.0, a development
  dependency that no source imports, drives the adapter with its own client
  (`ClientFactory` over `JsonRpcTransportFactory`) against its own server
  (`DefaultRequestHandler`, `InMemoryTaskStore` and
  `JsonRpcTransportHandler`), served in process by a `fetch` that answers as
  its Express handler does. Its server differs from the A2A Python SDK's in
  two ways that the test states: its own failed task keeps the status message
  in the history (2 messages, not 1), and it words its errors otherwise
  (`Task not cancelable: <id>`) with the same codes, so its client raises the
  same error classes. The adapter answers as the Python SDK's server does,
  which `a2a-wire.json` pins for all three.

## Slice 5d: the proposal swap

- **Adapter.** `perturb-agents/fetch` gains `ProposalSwap`, the closed
  `proposal.v1` fixture of `transport.py` (a function, a subject field and an
  amount field, the requested and substitute subjects, an amount from 1 to
  1,000,000), and `PROPOSAL_INTERVENTIONS`, which enables `swap_subject` in
  the response phase. `faultFetch(session, inner, { proposal })` acts as the
  one rule of the one call of a `proposal.v1` definition, refuses any other
  HTTP fault on a call, and is offered to no exploration.
- **The request first.** With a fixture, the adapter reads the request's
  body before it sends it, tees a stream so the inner `fetch` still gets one,
  and ends the arm as Infrastructure Error unless the request calls a model
  API under the `model` operation and its `stream` is a boolean or absent.
- **A fixture read as Python reads it.** A model's answer is read strictly:
  `JSON.parse` keeps each number's text where it is not a safe integer,
  refuses an integer of more than 4,300 digits and a number that is not
  finite; a scanner refuses a member named twice in one object, also when
  one name is escaped, and nesting deeper than 64; a string or a name with an
  unpaired surrogate is refused, and so is a byte order mark. A stream's
  events are read alike and refused after `[DONE]`.
- **The swap.** The functions of an answer are taken in the order the SDKs
  consume them: one chat choice and its function tool calls, or the Responses
  `function_call` items; in a stream, the calls in index order with one type
  and one name, their arguments joined from the deltas and equal to every
  event that states them whole. The first function of the fixture's name is
  swapped when its arguments are the closed shape; the new arguments are
  spread over the deltas by code points and written to every whole event.
  The facts `selected`, `before`, `after`, `no-target` and `non-success` go
  to the arm's tape, as in the other two.
- **`ExperimentStopped` passes through.** Python's stop is a
  `BaseException`, which the adapter's `except Exception` does not turn into
  a defect, so the TypeScript adapter rethrows it and turns only other errors
  into the defect.
- **Python and .NET disagreed.** On a JSON answer, Python skipped a function
  whose name was neither a string nor null, while .NET's `GetValue<string>`
  threw and ended the arm as Infrastructure Error; on a stream both refused
  it. Python now refuses it on both, and `proposal-swap.json` gained the
  two vectors that pin it.

## Slice 6a: init, compare and pool

- **API.** `pool(runs, { bound, confidence })`, `comparison(before, after)`
  for two runs or two pools, `reportPool` and `report(after, dir, before)`
  port `reporting.py`'s pool, comparison and their writers, with the same
  guards in the same order: the executable design apart from the seed, one
  variant, the host's manifest entries outside `perturb.*` (the first that
  differs in Python's order is named), 1 to 100 runs, a bound and confidence
  in range, a confidence only with a bound and no bound for a definition that
  declares its sampling. A pool's verdict is its worst run's or, for
  independent sampling, its assurance's. Pairing takes the k-th run of a
  seed with the k-th run of it on the other side.
- **Python's bytes.** `pool.json`, `comparison.json` and a report's embedded
  comparison are written with Python's `repr` floats and key order. The
  paired interval's denominator can pass 2^53, so it is a `BigInt` product
  converted once, as Python converts an integer. The McNemar p-value is the
  exact tail, a `BigInt`, times 2^(1−n), rounded once to binary64, half to
  even, subnormals included, as Python's `Fraction` rounds it.
- **Command line.** `init`, `compare` and `pool` check their arguments in
  Python's order before they read a record, print the same lines and exit by
  the same codes; `pool` reads its records as argparse reads one `nargs="+"`
  positional and a `--before` that takes values up to the next option. A
  `--` joins the run of positional values it is in, and everything after it
  is a value, a later `--` included; only the first is dropped. As argparse
  does, `pool` leaves a run after an option over, `--` and all, and a
  refusal of left-over arguments names the top-level parser (`perturb:
  error:`). Python 3.12 and 3.14 read 15 such argument lists alike, and
  TypeScript now exits as they do on each; the code review of the slice
  found that `pool a -- b` pooled two records in Python and was refused in
  TypeScript. The .NET command line refuses `--` everywhere, as it did
  before.
- **Two findings.** The engine's `distinct` left out an event's virtual
  `time`, which Python's dataclass equality and .NET's serialized event
  include, so a timed record could count fewer patterns; it now includes it,
  with a test whose negative control has equal times. Comparing exact JSON
  on random pools found one last-digit difference in an unpaired Newcombe
  interval in 300 cases: Python's `** 2` and .NET's `Math.Pow` call the
  Windows C runtime's `pow`, which is not correctly rounded for about 0.055%
  of the squares, and the cancellation in `d − sqrt(…)` moved the limits by
  up to 16 units in the last place. That is within the contract's 1e-12, but
  it made the bytes depend on the platform. All three SDKs now square by
  multiplying, which IEEE 754 rounds correctly everywhere; each has a test
  with the two cases found, which fails in Python with `** 2` and in .NET
  with `Math.Pow` on Windows.

## Slice 6b: the npm package

- **Tarball.** `npm pack ./typescript --ignore-scripts` writes
  `perturb-agents-0.1.0.tgz`: `package.json`, `README.md`, `LICENSE` and the
  build of `src` with its declarations, the two report templates and
  `refund.json`, 40 files and about 188 kB. `files` keeps out the tests and
  the examples. `typescript/LICENSE` is a copy of the repository's, as
  `python/LICENSE` is, and the install test requires the copies to be the
  same bytes. The package stays `private`, so `npm publish` refuses it.
- **Gate.** The `checks` job packs it after the NuGet packages, from the
  build the TypeScript gates made, and `conformance/install.py` installs it
  in an empty project with `npm install --offline --ignore-scripts`, an empty
  cache and a registry address that answers nothing, so only the tarball can
  satisfy it. There the installed `perturb` runs `init`, `validate`, `run`
  broken and fixed, `compare`, `explore` and `pool --before`, as the wheel
  and the .NET tool do; the four entry points import from the consumer;
  `index.d.ts` is present; and the README's example, saved as
  `first-agent.ts` and run by Node.js (22.18 or later strips its types),
  prints what the README shows. The `semantic` commands were skipped for
  TypeScript until slice 7. `pool --before` now runs for the wheel and the tool too.
  `install.py --runtime typescript` runs this part alone.
- **Negative controls.** With a runtime dependency added to `package.json`
  the offline install fails with `ENOTCACHED`; with one byte added to
  `typescript/LICENSE` the license check fails; with one refund count changed
  in the README's printed output the example check fails. Each passed again
  once restored.

## Slice 7: the semantic envelope

- **Module.** `src/envelope.ts` ports Python's `semantics.py` envelope and
  `semantic_search.py`: `SemanticPlan`, `SemanticRun`, `runSemantic`,
  `SemanticSearch` and `exploreSemantic`, exported from the package. A plan
  compiles to the native scheduler as one rule and the profile's evaluator
  checks, as in Python; the profile's spec, fault and evaluator, which slice
  3c kept private, are now `@internal` exports of `semantics.ts`. The layer
  rule puts the envelope above the engine, the reader, the report writer and
  the profiles, and below the command line and the index.
- **Tape.** An arm's tape anchors each fact after the events recorded so far
  (`Session.recorded()`, internal), holds at most 64, refuses an anchored
  fact or one the profile's validator refuses, and latches the arm as an
  Infrastructure Error even if the host catches the error, as Python's
  collecting `Tape` does. A row that ended early keeps no facts; a tape that
  was never kept for a row that needs one is a defect, as Python's lookup
  raises, never an empty projection.
- **Reader.** `SemanticRun.parse` checks the byte budget (4 MiB, 18,000
  braces, 64 brackets, 100,000 commas), reads the rows as a v1 record of the
  compiled definition, places each fact in its slot, recomputes every
  decision and issue, and compares the record it would write with the input,
  types included. `SemanticSearch.parse` holds each run to a record's budget
  measured on the compact ASCII JSON Python writes it as, then reads the
  decoded run directly: Python decodes that text again, and the value is the
  same. A run of 1.4 MB in UTF-8 is 4.2 MB once each `é` is an escape, and
  all three readers refuse it. `pythonJson` now writes a decoded float as
  Python writes the float it read, `1e400` as `Infinity`.
- **Commands.** `semantic run`, `explore`, `verify` and `verify-search` read
  the file up to one byte past the action's limit (64 KiB, 4 MiB, or 8 MiB
  and 64 KiB for a search), so the reader states why a longer one is
  refused, print Python's lines, write the record, the findings and
  `report.html` from `semantic.html` with the summary HTML-escaped, and
  remove another kind of run's files from the folder. Usage errors name the
  parser argparse would (`perturb semantic run: error: ...`). The package
  ships `semantic.html`, and `install.py` runs `semantic explore` and
  `verify-search` from the installed TypeScript package as from the wheel and
  the tool.

## Consequences

- Slice 1 passes 526 tests in about 2.3 s: the 117 oracle cases and their 70
  forgeries, the refund golden sequence, the attempt, fault-pair,
  commit-binding and corpus vectors, the 34 assurance cases, the 27 phase
  cases (12 refused, each accepted in v1 as the negative control), the
  sampling and relation definitions, engine tests for each outcome,
  cancellation path and refusal, and the README's example, which must find the
  second refund and match the file it runs. A 1,000-case sweep (626
  forgeries) passed in 1.8 s.
- Negative controls, each applied to the engine alone: drawing R-SCHED-5's
  sample from a different hash, resuming deferred gather members last in,
  first out instead of first in, first out (R-GATHER-3), ending R-SCHED-4's
  window one call early, skipping record verification (58 tests fail),
  skipping the run verdict check (6 fail), calling one distinct outcome
  uniform no longer (2 fail) and not refusing phase conflicts (12 fail). Each
  made the suite fail. Two single-line mutations of the reader were masked by
  a second check of the same rule, which is the intended redundancy.
- `scripts/qualify.py` builds and tests the engine in the `checks` job and in
  `--quick`; the hosted CI sets up Node.js 22 there, and a `node-versions` job
  runs the suite on Node.js 24 and 26. `scripts/workflows.py` requires the
  Node.js setup in exactly the jobs that run these gates.
- The API snapshot only adds the `typescript` key.
- `conformance/fitness.py` allows one `AsyncLocalStorage`, created at module
  level; a storage per session is refused. The 10,000-case sweep takes 17 s on
  Node.js 22.23.2 with one storage and stalls past 90 s with one per session.
- Slice 2 adds 50 tests (576 in about 2.3 s). On the six definitions at the top of
  `experiments/`, both variants, the TypeScript command line writes the
  `run.json`, `stats.json`, `junit.xml` and `report.html` that the Python one
  writes, apart from the manifest that names the runtime, and prints the same
  summary, dry run and replay; each replays the other's
  record. The 7 runs of `sampling.json` give the same records, its 14
  forgeries are refused alike, and the 35 attempt vectors give the same
  replays and reports. Each of the 18 mutation controls fails the suite, and
  the 18 run in about a minute.
- Slice 3a adds 115 tests (691 in about 2.3 s): the 32 operator, 13
  admission and 31 invalid-definition vectors of `facts.json`, its 4 `stock`
  runs and 30 forgeries, and tests of `observe`, the round trip and the
  command line's text. On `experiments/stock/hold.json` and `hold-v1.json`,
  both variants, the TypeScript command line writes Python's four files byte
  for byte apart from the manifest and prints the same summary, dry run and
  replay. Fifteen fact mutation controls join the 18; the 33 run in 58 s.
- Comparing the dry runs in three command lines found that the .NET command
  line printed a `count` or `permits` check without its fields and a
  `committed` check without its operation. It now prints every field in
  Python's order and form.
- Slice 3b adds 105 tests (796 in about 2.7 s): the 4 definition, 30 invalid,
  1 unrunnable and 14 run vectors of `outage.json`, its 39 forgeries, the exit
  test with its v1 negative control, twelve tests of the clock and its
  defects, a deferral that only a release followed, and the command line's
  text, and two of the order of entries. Every forgery is refused with
  Python's message. On both definitions
  in `experiments/domains` and the 14 runs, the TypeScript command line writes
  Python's four files byte for byte apart from the manifest and prints the
  same dry run and replay. Twenty-three outage mutation controls and six of
  the order of entries join the 33 (62).
- Two of those controls survived at first. Counting a transition as another
  call's event for a deferral was caught once a test pinned Python's record
  of a read that waits past an outage while another call defers. No vector
  ended with a transition, so none showed that a completed arm cannot end
  before the transitions it owes; the new run `after-last-mark` and forgery
  `trailing-outage-dropped` do, with a matching control in Python and C#. The
  .NET forgery test wrote `null` where a vector removes a list item, so a
  removed event was refused as a null one; it now removes the item.
- Slice 3c adds 130 tests (926 in about 3.0 s): every row of the 65 shared
  cases, the definitions, invalid definitions, runs and forgeries of
  `profiles.json`, the negative-control host, the proposal host with its swap
  and forgery, the pairing of each treatment with its own control when it
  runs and when it is read, and a direct test of each binding rule. On the 5
  runs and the 65 cases, the TypeScript command line writes Python's four
  files byte for byte apart from the manifest and prints the same replay and
  dry run, and every forgery gets Python's exit code, output and message.
  Twenty-two profile mutation controls join the 62 (84).
- Five of those controls survived at first: pairing a treatment with the
  first control when it runs, and removing any of four binding rules (policy
  evidence, an authority plan, an authority observation's call, an authority
  ledger's commits). Python's suite let the same four rules go too. A test now
  pins the pairing with a proposal host that proposes a different unit in
  each trial, and `profiles.json` gains four forgeries that each break one
  binding and nothing else (`evidence-unbound`, `plan-unbound`,
  `dispatch-at-injection` and `commit-dropped`); all three readers refuse
  them, and a control in each runtime that removes one of the four rules or
  the refund availability rule is caught.
- Slice 4a adds 87 tests (1,013 in about 3.7 s): every test of
  `test_explore.py`, `test_port.py` and `test_boundary.py`, including the
  shared `explore-varied.json` document written byte for byte, the 45 cases
  of `boundary.json` (39 forgeries and 6 accepted searches), and the command
  line's `explore` and `verify-search`. Before `compare.py` ran them, a serial
  comparison wrote 24 byte-identical explorations in Python and TypeScript
  (every definition of `experiments/explore`, `experiments/*.json` and
  `experiments/attempts`, both variants, a budget of 4 and a quoted
  hypothesis), each command line verified the other's 22 documents with the
  same output and exit code, and both readers refused every forgery with the
  same message. In `compare.py` the exploration checks took 31 s
  (boundaries), 23 s (explorations), 4 s (attempts), 28 s (facts) and 54 s
  (outages) on the development machine. Twenty-four exploration mutation
  controls join the 84 (108).
- Porting the reader found a Python defect: a forged `explore.json` whose
  evidence `trial` was a list made `verify-search` exit 1, the violation code,
  with `TypeError: unhashable type: 'list'`, where C# refused it with 2. Both
  readers now require each evidence row's trial to be an integer before they
  compare them, so a list, a boolean or a decimal is refused as what it is,
  with the same message, and the forgery `evidence-trial-as-list` holds all
  three readers to exit 2.
- Eight controls survived at first. Five were gaps that every runtime shared
  or that the TypeScript suite had not pinned: no test registered a handler
  for fewer kinds than an adapter offers, so dropping the filter went
  unnoticed in Python and C# as well; no forgery understated only the
  `exposed` count of an extended candidate; and no test made a site's
  offers or commit differ between arms or named two values of one effect.
  Each runtime now has a test that a kind without a handler is not offered,
  with a control; `boundary.json` gains `extension-exposed-understated`,
  which all three readers refuse; and four TypeScript tests pin the rest. The
  other three are equivalent for every document a reader can see: without
  the check that each candidate is the next proposal, any reordering marks a
  later proposal as run too early and the search comes up a candidate short;
  and for agents whose calls come in one order a two-fault set is proposed
  from one frontier only, so counting placements that fit elsewhere changes
  nothing. They are not in the gate.
- Slice 5a adds 64 tests (1,077 in about 3.7 s). They cover:
  - every case of the four rewrite vector files under v1 and v3alpha1;
  - the four surfaces (Chat Completions and Responses, streamed or not) read
    through the SDK, with its own errors and retries;
  - notes, cancellation, `cut`, the replaced headers and the bodiless
    statuses;
  - the carried request's negative control and a gather's model requests;
  - `explore-model.json`, written byte for byte.
- A differential check found two defects in Python and C# and three vector
  gaps. It ran Python's rewrite against TypeScript's on 4 seeds × 4,347
  random mutations of the vector bodies.
  - Python's transport turned only a `ValueError` into a defect, so the
    `TypeError` of an object where a choice's index belongs escaped. The
    scenario caught it and the arm passed.
  - C# keyed that choice by its JSON text and rewrote the body.
  - The new vector case `object-index` holds all three SDKs to Infrastructure
    Error.
  - `chat-legacy-call` and `responses-custom-call`, in `truncate.json` and
    `content-filter.json`, pin that a legacy function call and a custom tool
    call are dropped as tool calls. No vector had held any SDK to that.
  - After the fixes, the check found no mismatch.
- Twenty-one TypeScript controls join the 108 (129): 19 for the adapter and
  2 for the carried request. Six controls cover the Python and C# fixes and
  the new cases.
- Slice 5b adds 67 tests (1,144 in about 3.8 s). They cover:
  - the 48 cases of `mcp-wire.json` and the tool lists of `mcp-tools.json`;
  - the exit test: a client of the official MCP TypeScript SDK 1.32.3 sends
    a refund twice in one session and is told after the first that the
    session is lost; it keeps the session, its second refund and its
    `terminateSession` get 404 without reaching the server, and a new session
    reads the status. The server refunds once in the treatment and twice in
    the control;
  - an endpoint table of 33 pairs and 25 URLs that `urlsplit` refuses;
  - bodies from a `Request` and a stream, a write read whole before its
    probe, bodiless answers, a replace's compact JSON, and 18 bodies read as
    Python reads their bytes.
- A differential check compared TypeScript's endpoint and tool-call reading
  with Python's on random URLs and bodies. Earlier seeds differed only on an
  IPvFuture literal outside ASCII, a URL that httpx refuses, so Python's
  adapter never sees it. Seeds 11 to 14 gave no difference on
  16,000 URLs (about 11,200 with an endpoint) and 16,000 bodies (1,153 tool
  calls, 183 that could not be written back, 270 batches).
- Fifty-nine TypeScript controls join the 129 (188). Of 60 candidates, 38
  were caught at first, and 6 had to be reworded because they did not compile
  or did not change the URL they targeted. Fifteen were gaps:
  - no test pinned an IPv4 part limit, a full-width colon in the user part,
    a write that does not commit, `DEL` in compact JSON, the UTF-8 decoder's
    ranges, trailing text, a form feed, a raw control character, or an
    escaped high surrogate before a non-surrogate escape;
  - the test of a whole read asserted inside the scenario but never read the
    arm's outcome, so `content-encoding` kept went unnoticed.

  The last candidate is equivalent: `session_lost` checks that the call it
  marks is the fault's operation, but the engine refuses an operation nested
  in another, even one started from a timer inside the call. It is not in the
  gate.
- An adapter's mutants now run its own suite, which fails whenever the whole
  one would; the engine's run every suite. Each of the 19 fetch and 59 MCP
  controls is caught by its own suite alone.
- Slice 5c adds 85 tests (1,229 in about 3.7 s). They cover:
  - the 59 cases of `a2a-wire.json`;
  - the agents, probes and fixtures that `wireFetch` refuses, misuse of both
    kinds, the exposure of `task_failed_after_commit` after a later rule, a
    lost reply, a replace or a timeout, a caller's abort, and two rules on one
    call;
  - the exit test: through the A2A JavaScript SDK 1.3.0's client and server,
    a task that either kind failed reads as failed through `GetTask`,
    `CancelTask` and `SubscribeToTask`, as the agent's own failed task does,
    while the agent knows it as completed or not at all;
  - exploration, which places both kinds at a message and finds the client
    that takes any answer as done;
  - the MCP suite's endpoint, body, whole-read, bodiless, compact JSON and
    surrogateescape tables, ported; 37 answers that
    `task_failed_after_commit` reads; 16 `historyLength` values; a batch, a
    notification and the other task methods' `historyLength`.
- A differential check found no difference from Python: the 37 answers and
  16 `historyLength` values through `_remote` and `_task_request`, and two
  random seeds of 4,000 agent URLs each against `_endpoint`, about 3,000
  request URLs each, and 4,000 bodies each against `_message` and
  `_task_request` (476 messages, 87 task requests, 72 that could not be
  written back, 113 batches and 537 messages of protocol 0.3).
- One hundred and eighteen TypeScript controls join the 188 (306): 41
  repeat the MCP adapter's controls on the copied helpers and 77 cover the
  adapter's own rules. Of 120 candidates, 107 were caught at first and 8 did
  not compile. Three were gaps: no test sent a batch whose only message was
  of protocol 0.3, a message without an id, or a `historyLength` on a task
  method other than `GetTask`. Two are equivalent, an empty host refused
  before the ASCII form, which the check after it refuses too, and an empty
  id, which every use passes over as it passes over none; they are not in
  the gate.
- Slice 5d adds 146 tests (1,375; 210 in the fetch suite).
  They cover the 57 cases and 14 requests of `proposal-swap.json`; the exit
  test, where the OpenAI Node SDK reads both APIs, JSON and streamed, through
  a broken and a fixed host; the fixture's checks, the request's body forms,
  the one-rule guards, a stop, a failing report and a deadline; and 38
  requests and answers whose treatment Python settles beyond the vectors.
- A differential check found no difference from Python: seeds 1, 2, 3 and 7,
  21,000 generated answers in all against `_rewritten` (both APIs, JSON and
  streamed, two fixtures; 3,050 that reached the target, 9,098 without one
  and 8,852 refused) and 7,000 request bodies against `_fixture`. With two
  rules of the TypeScript build deliberately broken, the same check reported
  211 differences. On the final code, seeds 7 and 11 (8,000 answers and
  2,666 requests) found none either.
- One hundred and six TypeScript controls join the 306 (412). Of the
  first 103 candidates, 86 were caught at first and 12 did not compile under
  the strict configuration (a symbol left unused) and were reworded. Six were
  gaps: no test streamed a member that is not a string, a custom tool call
  before the target, a name before any arguments, or deltas that a done
  event contradicts with valid arguments, and none answered with a Responses
  item that is neither a message nor a call, or with arguments that already
  name the substitute in other spacing. Sixteen more rules had been set
  aside as equivalent; run as mutants, three were gaps (a done item at an
  output index below 0 or at 2^31 or more, and a delta event without its
  delta), and one was dead code, the strict reading's own copy of a stream
  event's data, which was removed. Without it, the reader's number text
  mattered only to a JSON answer, and no test sent one with an integer
  beyond 2^53; one test now does.
- Slice 6a adds 49 tests (1,424). They port `test_statistics.py`, including
  Newcombe's Table III and published example, the McNemar bits of 13 cases
  down to the smallest subnormal, the pool's guards, warnings and assurance,
  and the files a pool and a comparison write. They also cover the pools and
  comparisons of `sampling.json`, profile runs that pool and compare, and the
  three commands.
- A differential check found no difference from Python after the fix: seeds
  1 to 5, 13,000 random pools, statistics and comparisons compared as exact
  JSON, refusals included, and 7,449 McNemar pairs, 207 of them subnormal.
  The check's own controls held: changing `n / 2` in the paired correction
  to `n / 3` gave 24 differences. A residue of 1,000 rather than 10,000 went
  unseen until seed 1,007 joined the Python, .NET and TypeScript tests and
  the check's seeds.
- `conformance/compare.py` pools, bounds and compares in the three command
  lines and requires Python's `pool.json`, `comparison.json` and printed
  lines from TypeScript byte for byte; .NET's agree to 1e-12.
- Fifty-four TypeScript controls join the 412 (466). Forty of the first
  fifty were caught at first.
  Ten were gaps: no test pooled a violation with an incomplete run, warned
  of a run that ended in Infrastructure Error, compared with attrition on the
  before side or under the paired interval, chose the method with only one
  side uniform, or looked for the before record in a report, and the command
  line's size and bound checks were tested only with records that exist, so
  checking after reading passed. The tests now cover each. A Python or .NET
  control that restores `** 2` or `Math.Pow` is caught on Windows only, so the
  gate, which runs on Linux, does not hold one. Four more pin how `--` is
  read, and all four were caught.
- The packaged install takes about 2 s for TypeScript on the workstation:
  no download, no install script and no runtime dependency.
- Slice 7 adds 21 tests (1,445): a port of `test_evidence.py` with every
  shared semantic vector and rejection, round trips, the tape's anchors,
  refusals, stops and deadlines, the structural budgets and Python's float
  text, and three command line tests in the place of the one that required
  the refusal. `conformance/compare.py`'s semantic check runs in
  the three command lines in about 2 minutes on the workstation.
- Fifty-one TypeScript controls join the 466 (517). Forty-seven were caught
  at first and two did not compile under the strict configuration and were
  reworded. Two were gaps: the command line's read limits of a record and a
  search were tested with whitespace after the document, so a shorter read
  still parsed. The tests now pad before it, as Python reads it too. The
  model's `unsupported` refusal, unused once every command was ported, is
  removed.

## Limits

- The A2A JavaScript SDK's server keeps a failed task's status message in its
  history and words its errors otherwise. An agent served by it answers
  `GetTask` with two messages where the adapter answers with one, as the A2A
  Python SDK's server does.
- On bodies no API writes, the three SDKs still differ in ways no vector
  pins. C# keys a choice by its JSON text, so a null index is choice 0, `1.0`
  and `1` are two choices, and an array output type is rewritten where
  Python and TypeScript refuse it. C# renumbers a Responses `output_index`
  only below 2^31.

- Host work that ignores `session.signal` keeps running after an arm is
  abandoned; the record is still correct, but the process holds the work until
  it settles.
- The package is not published: it installs from the tarball that `npm pack`
  writes, and publishing waits for the owner to reserve the name and set up
  provenance.
