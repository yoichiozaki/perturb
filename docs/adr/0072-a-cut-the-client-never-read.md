# 0072 - A cut that the client never read

**Accepted.** The HTTP adapters (`FaultTransport`, `FaultHttpHandler`,
`faultFetch`) report `cut` as applied when the client reads up to the cut and
gets the transport's error, and as ineffective when the client closes the
body first. An adapter reports through a new port method, `try_expose` /
`TryExpose` / `tryExpose`, which drops a report that comes once the arm has
ended or while it stops, so the effect stays `unknown`
([#84](https://github.com/yoichiozaki/perturb/issues/84), slice E; astra P3
of the [2.0 review](../reviews/2.0.0-review.md)). Definitions, records and
readers keep their shape.

## Context

- `cut` sends the real request and returns the real status and headers with
  a body that stops halfway with a dropped connection. It was reported
  applied as soon as the adapter returned that response
  ([ADR 0022](0022-exposure.md)).
- A client that never reads the body, or reads only its start and closes it,
  never meets the cut. It received what it would have received from the real
  body. So an applied `cut` let such an arm pass as if the agent had survived
  a dropped connection that it never saw. That is the "application at the
  seam does not establish a changed consumer input" of astra P3.
- The adapter cannot know at return time whether the client will read: the
  OpenAI SDKs read a whole answer, a streaming agent may stop at the answer it
  wants, and a host may leave a body unread. The adapter can see the read that
  meets the cut and the close that comes before it.
- Those can come after the arm ended, from a body that the scenario left
  open, or while it stops, from a body that a cancelled scenario closes as it
  unwinds. `expose` then raises: after the end, "Session ended"; while
  stopping, `ExperimentStopped`. Neither belongs in the client's read or close.

## Decision

- **When a cut is applied.** The cut is applied when the client asks for the
  bytes after the kept half and the adapter raises the dropped connection:
  Python's stream raises `RemoteProtocolError`, C#'s `HttpIOException`
  (`ResponseEnded`), and TypeScript's stream errors with `TypeError`. It is
  ineffective when the client closes the body first: Python's
  `aclose()`, C#'s `Dispose()`, TypeScript's `cancel()`. A body that is neither
  read to the cut nor closed while the arm runs leaves the cut `unknown`. A
  body of nothing keeps nothing, so its first read meets the cut. A
  TypeScript response whose status cannot carry a body (`BODILESS`) cannot
  carry half of one, so the client gets the error as its answer and the cut
  is applied at once; Python and C# give it the first read's error.
- **Reads, not buffers.** TypeScript's stream is created with
  `highWaterMark: 0`, so it is pulled only when the client reads. With the
  default, the stream would pull before any read, and an empty body would
  error at once.
- **The other effects of the request.** Only the last effect on a request
  acts. The adapter reports the earlier ones ineffective as soon as it holds
  the body, before the client reads it, as it did before.
- **`try_expose`.** `Port.try_expose(attempt, rule, applied)` (C#
  `Port.TryExpose`, TypeScript `port.tryExpose`) reports as `expose` does and
  returns true, unless the arm has ended, reached its deadline or is stopping
  (a stop was asked, or `PERTURB_STOP` is set): then it reports nothing and
  returns false. It refuses a wrong or second report as `expose` does. An
  interrupted arm, which a cancelled request already ended as Infrastructure
  Error, is not exempt: a report there raises, as any other work does. C#
  cancels the arm's token at the deadline, at a stop and at the caller's
  cancellation before it ends the arm, so `TryExpose` also drops a report once
  that token is cancelled: a body disposed by a callback on the token reports
  nothing. Python and TypeScript end the arm before they cancel its work.
- **Once.** A C# or Python stream reports once, whatever the client does
  after the first read or close. A TypeScript stream that errored is never
  cancelled and one that was cancelled is never pulled, so it needs no guard.

## Consequences

- A `perturb.dev/v3alpha1` arm whose agent never reads a cut body is Not
  Exercised with `unexposed-N` instead of Passed. A search marks such a
  candidate `ineffective` when the client closed the body, and `incomplete`
  when nobody reported, as for any unknown effect.
- The reference hosts and the shared exploration read every answer to the
  end, so their cuts stay applied and their records and
  `conformance/explore-model.json` do not change.
- Each suite gains the same cases: a read, a close of a body and of an empty
  body, a body left past the arm and read afterwards, a close while the arm
  stops, and an earlier effect reported at once; TypeScript also has the
  bodiless status, and C# a body disposed as the token of its arm cancels at
  the deadline, ten times over because the disposal races the end of the arm.
  The negative control is the previous adapter, which
  reported every cut applied: it fails the close, the leftover body, the
  close while the arm stops and the earlier effect.
- `try_expose` is new public API in the three runtimes. `expose` keeps its
  behavior.
