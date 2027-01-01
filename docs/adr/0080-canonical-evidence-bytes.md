# 0080 - Canonical evidence bytes

**Accepted.** A `perturb.dev/v3alpha1` run record and exploration have one
byte representation, which the contract states in six rules
([Canonical evidence bytes](../../spec/contract.md#canonical-evidence-bytes)):
ASCII without whitespace, fields in the schemas' order with `apiVersion`
first, data maps in UTF-16 ordinal order, arrays as they are, ECMAScript's
numbers, and `manifest` last. Two runtimes that observed the same evidence
write the same bytes before the manifest
([#95](https://github.com/yoichiozaki/perturb/issues/95)). `v1` and `v2`
documents keep their bytes.

## Context

- [ADR 0038](0038-typescript-engine.md) and
  [ADR 0046](0046-one-command-line.md) made the three runtimes write the same
  files by copying what Python's `json.dumps` and its dataclasses happen to
  write. That rule is Python's implementation, not the contract: a fourth
  implementation could not follow it without reading the Python SDK, and a
  reordered dataclass field would change every file.
- Python's order had accidents. A definition inside `run.json` wrote
  `apiVersion` after `deadline_ms`, while `explore.json` wrote the same
  definition in another order. `metrics` of a run kept the order in which the
  scenario returned them, and those of an exploration were sorted.
- Python writes the float `1.0` as `1.0` and `1e-07` where JavaScript writes
  `1` and `1e-7`. A parsed comparison hides the difference and a byte
  comparison does not.
- The manifest names the SDK, its version, the runtime and the system, so
  whole files of two runtimes never match. Comparisons removed it with a
  pattern, which also dropped the host's entries, although those describe the
  system under test and must agree.
- `v3alpha1` is unreleased, so its bytes can still change without a new
  contract version. After `perturb.dev/v3` is frozen they cannot.

## Decision

1. **Text.** Compact JSON in printable ASCII, as Python's
   `json.dumps(value, separators=(",", ":"), ensure_ascii=True)` escapes it:
   the short escapes where JSON has them, and lowercase `\uXXXX` per UTF-16
   code unit otherwise, a lone surrogate included. No byte order mark and no
   final line end.
2. **Fields.** An object with declared fields writes those it has in the order
   of `properties` in its JSON Schema. The schemas in `spec/` now list them in
   the order Python wrote a run's, with `apiVersion` moved to the front. A
   definition has this one order in a run, an exploration and a finding.
3. **Data maps.** An object whose keys are data is written in the ordinal
   order of its keys' UTF-16 code units.
4. **Arrays.** Their order is evidence and never changes.
5. **Numbers.** An integer keeps its exact value in plain decimal, without a
   conversion to a double, which would change `9007199254740993`. A
   floating-point number has ECMAScript's shortest form that reads back as the
   same double: an integral one has no fraction, one of 10^21 or more has an
   exponent, negative zero is `0`, and a value that is not finite is refused.
6. **Manifest.** The top-level `manifest` is the last field. The bytes before
   its comma are the evidence. Two records agree when those bytes are equal
   and the manifests' entries outside `perturb.` are equal.

Rules 1 to 5 also hold for every other JSON file of a `v3alpha1` run, pool or
search (`finding-N.json`, `changes.json`, `stats.json`, `pool.json`,
`comparison.json`) and for the JSON inside its HTML reports, where `<` then
becomes `\u003c`. The contract lists the fields of the three files that have
no schema. `manifest` in `changes.json` is an array of differences, not
provenance, so it stays in its declared place. Printed lines are unchanged.

The schema is the one table of field orders, so a new field gets its position
in the same change that declares it. Validation is unchanged: JSON Schema gives
the order of `properties` no meaning, and the change only moved members.
Canonical bytes are a duty of writers. Readers still accept any field order
and whitespace, because a reader judges what a record states.

## Alternatives

- **RFC 8785 (JSON Canonicalization Scheme).** It sorts every object, so
  `apiVersion` and `manifest` would sit in the middle and the evidence would
  not be a prefix, and it writes raw UTF-8, while the size bounds of
  [ADR 0044](0044-semantic-search-run-budget.md) and
  [ADR 0048](0048-search-record-bounds.md) count ASCII. Its number form and
  its UTF-16 key order are the ones taken here.
- **Keep Python's floats.** Two of the three runtimes would keep a copy of
  Python's `repr` for `v3alpha1`. `v1` files and printed lines still do.
- **Leave findings and derived files indented.** Each `v3alpha1` writer would
  need two serializers, and a finding would switch its layout at 65,536 bytes.
- **Move the manifest to a file of its own.** The evidence could be compared
  whole, but a record could then lose its provenance.
- **Apply the rules to `v1`.** Its bytes are released and its corpus is
  frozen.

## Consequences

- `v3alpha1` definitions change their field order in `run.json`,
  `explore.json` and `finding-N.json`; findings, `changes.json` and the
  derived files lose their indentation, and an integral rate is `1`, not
  `1.0`. No field, value, verdict or reader
  rule changes, and an earlier `v3alpha1` record that is otherwise valid still
  reads.
- A hash or byte comparison of a `v3alpha1` file across this change differs;
  write the file again from the record before comparing.
- Writers never convert an integer to a double: Python writes its `int`, C#
  the integer's own digits and TypeScript a `bigint` with every digit. A
  JavaScript `Number` is already a double, so it takes the floating-point
  form, which is the same text for every integer up to 2^53 - 1. Readers and
  validation do not change.
- The manifest's prefix is found by structure. A search for the text
  `,"manifest":` can stop at a metric or a host entry of that name.
- [`conformance/encoding.json`](../../conformance/encoding.json) holds values
  with their fields out of order and the exact text each runtime must write.
  Its comparison is of bytes: a parsed comparison would pass an encoder that
  breaks every rule here except the arrays'.
