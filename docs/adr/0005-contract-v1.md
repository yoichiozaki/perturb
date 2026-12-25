# 0005 — Contract v1: deadline, provenance and statistical comparison

**Accepted for 1.0.0.** `perturb.dev/v1` adds three things to the 0.1.0 contract (`perturb.dev/v1alpha1`):

- a per-arm `deadline_ms`;
- a run `manifest` for provenance;
- a Wilson/Newcombe comparison between two records.

It also allows custom fault kinds that a host registers. Readers in both languages accept both versions.

## Deadline

Under 0.1.0, a scenario that hung (a model call without a timeout, or a deadlock between agents) hung the whole run. CI then killed the job, and no record was written. Now each arm has a wall-clock limit (default 300 000 ms, range 100 to 3 600 000). When it elapses:

1. The engine cancels the arm and its managed children.
2. It waits at most one shared second.
3. It abandons anything still running.
4. It records **Aborted** with the issue `deadline`, and the run stops.

The deadline is a safety stop, not a verdict on the agent. Recording Passed or Failed would claim evidence the arm never produced.

The stop signal had a related problem. Agent frameworks turn tool exceptions into tool errors and keep looping: Microsoft Agent Framework in Python does this for any `Exception`, and `FunctionInvokingChatClient` in .NET does too. To survive that, Python's `ExperimentStopped` is a `BaseException`. In .NET, every exception can be caught, so the adapters translate `ExperimentStoppedException` into `FunctionInvocationContext.Terminate`. In both languages, the session re-raises the stop when the arm ends, so a host that swallows it still ends the arm Aborted. An adapter test in each language covers this.

## Provenance manifest

Section 9 of the vision asks the framework to track model, prompt, tool, framework and environment changes. The manifest maps labels to short printable values:

- The SDK writes `perturb.sdk`, `perturb.version`, `perturb.runtime` and `perturb.os`.
- The host adds up to 32 entries, such as a model deployment, `fingerprint(prompt)` or a framework version.

The manifest is provenance, not evidence, so it is excluded from run equality and from cross-language differential tests. Identical evidence from Python and .NET must compare equal even though `perturb.sdk` differs.

The manifest records values verbatim, so it must never hold secrets or payloads. A fingerprint (`sha256:` plus 16 hex digits) identifies a prompt without storing its text.

## Comparison statistics

`perturb compare` and `report` now write `comparison.json`, with a treatment failure-rate difference and a Newcombe hybrid-score 95% interval built from two Wilson intervals. The interval is checked against Newcombe's published example: 48/80 against 56/70 gives 0.0524 to 0.3339. The two languages agree to within 1e-12.

When both records have at most one distinct trial outcome, as in deterministic scripted runs, the verdict is the sign of the difference and no interval is given. Inventing sampling error there would be dishonest.

The gate stays strict. Exit 0 requires that the "after" record fully passes. A safety violation is not averaged away by a good interval.

## Compatibility

- A legacy definition runs and produces a v1 record with the default deadline.
- A legacy record keeps its version when re-emitted. Re-labelling it would alter evidence.
- Emitting a design in the legacy form fails if the design uses a non-default deadline or a custom fault kind, because v1alpha1 cannot express either.
- The 0.1.0 records from both languages are frozen in `conformance/corpus/v1alpha1/`. Tests read every one of them, check that writing it back gives an identical JSON document, and migrate each definition.

## Rejected alternatives

- **Change the default verdict on a deadline to Failed.** This would blame the agent for a harness timeout.
- **Put the model name into the design.** The same experiment must compare across models, and that is the main regression question.
- **A p-value from a two-proportion z-test.** It is badly calibrated at the small trial counts agents can afford (20 to 100). Wilson and Newcombe intervals behave well there and say directly how large the change could be.
