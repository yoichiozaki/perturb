# 0050 - What a record and a summary keep

**Accepted.** The manifest refuses the credential forms that CI and cloud
tokens take today and 32 bare hex digits under a service key; a summary prints
an exception's message only when Perturb's core wrote it; the pytest plugin
names a report's folder without the test's parameters; and a marker test in
every runtime, the installed wheel and the agents' environment shows that a
prompt, an argument, a reply, an exception and a test id reach no file, path or
summary ([#68](https://github.com/yoichiozaki/perturb/issues/68)). This amends
[ADR 0037](0037-attach-an-existing-agent.md).

## Context

- The contract says records never log raw arguments, exception messages,
  responses or the hypothesis, and that the manifest refuses common credential
  forms. Nothing checked the first claim end to end, and the second named
  eleven forms, which let an AWS temporary key (`ASIA…`), a Google API key, a
  Hugging Face, Stripe, GitLab or npm token, an Azure storage account key and a
  URL with a password through in all three runtimes.
- A summary is not a file Perturb writes, but pytest copies `assert_passed`'s
  message into its log and its JUnit file, and a CI system keeps both. Every
  runtime printed `caused by <Type>: <message>` for any exception: one a
  scenario raised, one a fault handler or a replacement raised, and the
  wire text an adapter passes to `Port.defect`. The harness printed a crashed
  request's exception the same way, and a custom handler that returned
  something other than `continue` or `fail` had its return value quoted.
- The pytest plugin named a report's folder after the whole test id, so a
  parametrized test whose id held a customer's data wrote it into a path and
  into the JUnit property that names the report.
- Before this change, planting six synthetic markers found the exception's
  in four of twelve Python summaries, and the test id in the report paths and
  the JUnit property; 18 of the new manifest vectors were accepted in Python,
  19 TypeScript tests and 20 C# tests failed.

## Decision

- **Patterns.** Each runtime adds the same alternatives to its value pattern:
  `ASIA[0-9A-Z]{16}`, `AIza[0-9A-Za-z_-]{35}`, `hf_[A-Za-z0-9]{30,}`,
  `[rs]k_(?:live|test)_[0-9A-Za-z]{10,}`, `glpat-[0-9A-Za-z_-]{20,}`,
  `npm_[A-Za-z0-9]{36}`, `[A-Za-z0-9+/]{86}==` and a URL with a password,
  `[A-Za-z][A-Za-z0-9+.-]*://[^/?#@ :]*:[^/?#@ ]+@`. 32 hex digits standing
  alone are refused only under a key that contains `endpoint`, `deployment`,
  `resource`, `account`, `api` or `service` in any case: there they are an
  Azure or service key, while under `dataset` or `commit` they are a digest
  and a 40-digit commit passes everywhere. `conformance/manifest.json` holds
  38 refused and 22 accepted vectors, each split into pieces so that the file
  holds no credential-shaped text for a scanner to flag. The three test suites
  and `conformance/compare.py` (`verify_manifest`, through the three command
  lines) check every vector: a refusal exits 2 and never echoes the value.
- **Authored messages.** The core marks the exceptions it wrote: an injected
  signal, a defect it latches for a rule the host broke, a refused metric and,
  in Python, the error it raises for a cancellation no caller asked for. A
  summary, `assert_passed` and the
  harness print `Type: message` for those and `Type (message not shown; read
  the row's error)` for any other, which the row's error still holds in memory.
  `Port.defect` passes wire text and is not authored. Python marks the
  exception with an attribute, since exceptions take no weak references; C#
  keeps a `ConditionalWeakTable` and TypeScript a `WeakSet`. A handler's wrong
  return value is no longer quoted.
- **pytest.** A report's folder is the test's id without its parameters,
  sanitized and cut to 100 characters, then `-` and 8 hex digits of the
  SHA-256 digest of the whole id.
- **Markers.** `conformance/markers.json` holds six markers.
  `conformance/markers.py` plants them in a prompt, a tool argument, a reply,
  an exception, the hypothesis and a test id across a failed run, an
  Infrastructure Error raised, handled, replaced and passed to `Port.defect`,
  an exploration, the harness (explore, write, reproduce, a crashed request and
  a failed control) and a parametrized pytest test with `--junitxml`, and scans
  every path, file and summary. Python runs it as a test, the wheel install
  check and `conformance/adapters.py` run it against the installed package and
  the agents' environment, and the TypeScript and C# suites plant the same
  markers natively. `conformance/adapters.py` also scans every file of the
  host runs for the reference agent's request, prompts and order data.

## Consequences

- A finding (`finding-N.json`) keeps the hypothesis: it is the author's
  definition, which `reproduce` runs and `compare.py` checks byte for byte, and
  the hypothesis belongs to the author, not to a customer. The marker scan
  allows the hypothesis marker in `finding-*` files only.
- An authored message may still quote a label the host chose, such as an
  operation or metric name; labels are 64 characters of `[A-Za-z0-9_.-]`.
- pytest names a test case with its parameters and quotes a failing test's
  arguments in the traceback; Perturb writes neither, and the scan allows the
  test id there.
- `conformance/adapters.py` does not scan `transcript.json`, which the live
  host writes as its conversation log and which holds the replies by design.
- Twenty-one Python, twenty C# and nineteen TypeScript mutation controls each
  remove one pattern, the hex rule's key or value condition or its boundary,
  or one authored mark, or keep the test's parameters in its folder.
- A pattern cannot recognize every secret or any customer data; the guide still
  tells hosts to record `fingerprint(value)` instead.
