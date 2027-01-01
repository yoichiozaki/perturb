# 0092 - The freeze of perturb.dev/v3

**Accepted.** At 2.0.0-rc.1 `perturb.dev/v3` is the last
`perturb.dev/v3alpha1` under its own name, with `sampling` required. The
three runtimes write only it, `perturb migrate` targets it, and nothing but
`migrate` reads the preview any more
([#96](https://github.com/yoichiozaki/perturb/issues/96), third slice; opus
F16, carbon F7 and astra F12 of the [2.0 review](../reviews/2.0.0-review.md)).
This carries out [ADR 0020](0020-road-to-2.md), and amends
[ADR 0027](0027-sampling-and-tolerance.md) (sampling was optional) and
[ADR 0083](0083-migrate.md) (its target had the preview's name).

## Context

- [ADR 0020](0020-road-to-2.md) wrote new evidence under a preview name while
  its shape could still change. It did: registrations, boundaries, calls on
  facts and byte order each made earlier preview records unreadable. A team
  cannot keep a baseline or an audit trail in a contract that does that.
- A definition could leave `sampling` out. The statistics then guessed from
  the rows: an interval when two outcome patterns differed, an exact sign
  when they did not. Whether trials are samples of one system or repeats of
  one script is something only the author knows.
- `perturb.dev/v1` definitions and records are in use. 2.x must not touch
  them.

## Decision

- **The contract.** `perturb.dev/v3` has the fields, rules and bytes of the
  last `v3alpha1` ([ADR 0080](0080-canonical-evidence-bytes.md)) and one more
  rule: a definition states `sampling`, `scripted` or `independent`. From
  here on a change that an earlier `v3` reader would refuse, or that changes
  a verdict, needs a new version.
- **Definitions.** A `v3` definition without `sampling` is refused, in a file,
  in code and inside a record. A `v3alpha1` definition is refused by both
  parsers, the harness and every command but `migrate`, which keeps every
  field it has and adds `scripted` where it had no sampling. `v1alpha1` and
  `v1` definitions run as before, throughout 2.x.
- **Evidence.** Every reader takes `v1alpha1`, `v1` and `v3` records, and
  refuses a `v3alpha1` record or search before it reads anything else in the
  file, a missing `sampling` included.
- **One line each.** The three runtimes say the same words, each refusal on
  one line that names what to do:

  | Refused | Line |
  |---|---|
  | A `v3alpha1` definition | `perturb.dev/v3alpha1 was a preview of perturb.dev/v3: run perturb migrate on this definition to write it in perturb.dev/v3` |
  | A `v3alpha1` record or search | `perturb.dev/v3alpha1 evidence was a preview, and Perturb 1.20 was the last version to read it: run its definition again after perturb migrate` |
  | A `v3` definition without sampling | `A perturb.dev/v3 definition states its sampling, scripted or independent: add it, or run perturb migrate, which adds scripted` |

- **`v2` through the ordinary commands.** `replay` verifies a
  `perturb.dev/v2` run and `verify-search` a `v2` search, and print what
  `semantic verify` and `semantic verify-search` print. They tell one by its
  `apiVersion`, as the output-folder rule already did
  ([ADR 0045](0045-output-folders.md)). `report`, `compare`, `pool` and
  `compare-search` keep refusing `v2`, which holds no statistics.
- **Shipped files.** The repository's `v3alpha1` definitions, vectors and
  golden records become `v3`. This is a rename, not a way to accept changed
  output: each regenerated file was compared with its predecessor and may
  differ only in the version and in a definition's `sampling`. The
  [status log](../development-status.md#the-freeze-of-perturbdevv3-96-slice-c)
  lists the files and every other difference.
- **The corpus.** [`conformance/corpus/v3`](../../conformance/corpus/v3)
  freezes 18 definitions, 90 records and 36 searches that the three command
  lines of this release wrote, as `corpus/v1` freezes those of 1.0.0. The
  three suites write each file again byte for byte,
  `conformance/compare.py` gives each runtime's files to another's command
  line, and `conformance/fitness.py` refuses a change to any corpus file by
  its digest in `corpus/SHA256SUMS`.
- **Versions.** The packages and the recorded `perturb.version` say
  `2.0.0-rc.1`, in Python `2.0.0rc1`, the form PEP 440 gives it. TypeScript
  drops its `-preview` suffix: a prerelease already says what it said.

Where the decision left a choice open:

- **The harness states `scripted`.** It did not say what its trials are, and
  a search accepts no other value. `migrate` writes the same for a design
  that stated none.
- **Defaults stay `v1`.** An `Experiment` built without a version and the
  definition that `perturb init` writes are still `v1`. Changing what an
  unstated version means would change definitions that nobody edited.
- **Shipped definitions say what they are.** The reference agents'
  definitions with 20 trials say `scripted`, because the gates run them with
  the scripted model. `campaign-ack-loss.json`, whose trials are samples of a
  live model, says `independent`.

## Alternatives

- **Read `v3alpha1` evidence as `v3`.** The reader of this release already
  refused most of what earlier previews wrote, and a record whose design
  states no sampling is not a `v3` record. Reading it would need a second
  reader for a shape that was never released as stable. Relabelling it would
  forge evidence.
- **Keep running `v3alpha1` definitions.** Their records would either claim a
  contract that no longer exists or another contract than their definition
  states. One `perturb migrate` ends the question.
- **Let `sampling` default to `scripted`.** It is the value `migrate` adds,
  and there it is printed as a change. As a silent default it would judge a
  live model's trials by an exact sign and never say so.
- **Freeze the files without digests.** Git shows a changed corpus file only
  to someone who looks. A file changed to fit a reader is the mistake a
  corpus exists to prevent, so it has to fail the build.

## Consequences

- Baselines that a harness accepted and searches to resume must be made
  again. Definitions, findings included, need one `perturb migrate`;
  [compatibility](../compatibility.md#migrating-from-1x-to-20) lists the steps.
- A harness run of several trials has no Wilson interval any more, and
  `compare` judges it by the exact method. A definition that wants an
  interval says `independent`.
- A campaign plan holds the digest of its definition, so a plan of a
  `v3alpha1` definition fits no `v3` record.
- `Experiment.V3` is a C# constant, which the compiler copies: a host that
  uses it must be rebuilt.
- The reference interpreters refuse a `v3` definition without sampling, and
  a `v1` one with it. Every `v3` script of the vectors now states
  `scripted`; only a script whose definition chooses between the two values
  counts as a vector of R-SAMPLE-1 and R-SAMPLE-2.
- Writing the files again found two defects older than the freeze, both fixed
  with it. `migrate` dropped the `script` of a distilled definition in all
  three runtimes, without a word. A C# refusal of a file that names an
  unknown field with a line break took two lines.
