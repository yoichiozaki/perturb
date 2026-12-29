# 0047 - A harness reproduces only the rules it states

**Accepted.** An attached harness runs a saved finding again only when the
definition judges every rule as the harness states it and nothing else; it
refuses an environment or agent whose identity it cannot follow; its narrative
names the call each injection belongs to; and both SDKs give a rule text one id
([#59](https://github.com/yoichiozaki/perturb/issues/59)). This amends
[ADR 0037](0037-attach-an-existing-agent.md).

## Context

- `reproduce` checked only that each goal a definition named exists. A saved
  finding whose bound was weaker (`min done 0` where the boolean invariant
  compiles to `min done 1`) passed a fresh run that violates; a goal or rule
  the definition omitted was measured and never judged. A definition edited by
  hand, or written before a rule changed, therefore passed unseen.
- C#'s `ReproduceAsync(path)` read the whole file as text, without the 64 KiB
  cap, and accepted a UTF-8 byte order mark, which every other reader refuses.
- Python followed an environment's or agent's identity with a weak reference
  and gave up when it could not take one: `environment=lambda: shared_dict`
  passed, sharing state between discovery, control and treatment, where
  `environment=Shop` was checked. A slotted agent, a list and `None` were not
  checked either. C# skipped value types, whose boxes are always new.
- The narrative named the last call before an injection. A deferred write
  commits, and loses its reply, after the calls that went first, so the lost
  reply was blamed on another tool.
- Python lowered a rule text with `str.lower()` and .NET with
  `ToLowerInvariant()`: `İ` (U+0130) became `i` and a combining dot in Python
  and stayed in .NET, so `"İstanbul ..."` had another id in each SDK, and the
  Kelvin sign became an ASCII `k` in both.

## Decision

- **Reproduce what is stated.** Before any request, `reproduce`
  (`ReproduceAsync`) compares the definition's checks with the checks the
  harness compiles: for each rule, the checks with its id (`min`/`max` on its
  metric, or the evaluator `goal.<id>`), in order; then any other check; then
  the one `require answered` that `answers` adds. The first difference is
  refused with a message that names the rule and both judgments, such as
  "The definition judges the rule 'A customer is charged at most once'
  (a-customer-is-charged-at-most-once) as at most 2, but this harness judges it
  as at most 1". The order of the rules is not compared.
- **Historical replay only when asked.** `historical=True`
  (`historical: true`) judges the arms by the definition's checks as saved; a
  rule it does not name is measured and not judged, and a goal it names must
  still exist. A violation of a saved bound states that bound.
- **One reader.** C# reads a finding file as the command line reads a
  definition: at most 64 KiB, UTF-8 without a byte order mark.
- **Identity or nothing.** An environment or agent whose identity the harness
  cannot follow is refused before any arm: in Python one that cannot be weakly
  referenced (a `dict`, a `list`, `None`, an instance with `__slots__` and no
  `__weakref__`), in C# `null` or a value type. The message says to return an
  instance of a class that holds it, built anew for each arm.
- **The call of an injection.** A step names the call an injection belongs to,
  which a `perturb.dev/v3alpha1` record states; in a `v1` record, where nothing
  can come between a call and its injections, it is the last call.
- **ASCII ids.** A rule id is made of the text's `[A-Za-z0-9]+` words with
  only ASCII letters lowered; every other character separates words.

## Consequences

- A finding written before a rule changed must be regenerated, or run with
  `historical=True` on purpose. Findings written by the same harness run as
  before.
- `environment=dict` and agents with plain `__slots__` now fail at
  `capabilities()` with that message; a class with a `__weakref__` slot passes.
- A rule text with non-ASCII letters whose lower case is ASCII, such as the
  Kelvin sign or `İ`, gets a new id in the SDK that lowered it. Findings that
  name the old metric are refused by the comparison above.
- [`conformance/rule-ids.json`](../../conformance/rule-ids.json) holds 15 rule
  texts and ids, read by both harness suites. `ReproduceAsync` gains
  `bool historical = false` before its cancellation token: a caller that passes
  the token by position names it, and a compiled caller is rebuilt.
