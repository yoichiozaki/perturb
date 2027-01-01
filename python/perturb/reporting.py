"""Bounded record reader and offline output formats."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
from importlib.resources import files
from math import comb, sqrt
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, TypeVar, cast
from urllib.parse import quote
from xml.etree import ElementTree as ET

from ._encoding import canonical_json
from .engine import (
    MAX_METRICS,
    Assurance,
    Event,
    Run,
    Trial,
    Verdict,
    _arms,
    _assurance,
    _assurance_text,
    _evaluable,
    _exhausted,
    _Facts,
    _model_turns,
    _Schedule,
    evaluate,
)
from .exploration import (
    _HALT_ERROR,
    _PROFILED,
    _SAMPLED,
    MAX_BUDGET,
    MAX_DEPTH,
    MAX_WORK,
    Candidate,
    CandidateVerdict,
    Exploration,
    Exposure,
    Extension,
    SearchedCall,
    SearchHalt,
    Treatments,
    VariedCall,
    _blockers,
    _boundary_of,
    _bounded,
    _effects,
    _exact,
    _exposed,
    _exposures,
    _failed,
    _idle,
    _lone,
    _ordered,
    _Search,
    _shown_exposures,
    _Site,
    _sites,
    _treatments,
)
from .exploration import RECORD_LIMIT as _SEARCHED
from .model import (
    CLOCK_LIMIT,
    LEGACY,
    PREVIEW,
    PREVIEW_EVIDENCE,
    V3,
    VERSION,
    Capability,
    Check,
    CustomPhase,
    Experiment,
    Fault,
    Outcome,
    RecordedScript,
    RecordedTurn,
    Registered,
    _fields,
    _items,
    decode,
    integer,
    label,
    text,
)
from .obligations import KINDS, Fact, decide, read_decisions, read_facts

_STATUS: tuple[Outcome, ...] = (
    "Passed",
    "Failed",
    "Aborted",
    "Infrastructure Error",
    "Not Exercised",
    "Inconclusive",
)


def _verify(
    row: Trial,
    plan: Experiment,
    legacy: bool = False,
    control: tuple[Fact, ...] | None = None,
) -> None:
    injected, unfinished = (_attempts if plan.api_version == V3 else _trace)(row, plan)
    incomplete = {
        ("aborted",): "Aborted",
        ("deadline",): "Aborted",
        ("infrastructure",): "Infrastructure Error",
        ("unhandled",): "Failed",
    }
    if row.issues[-1:] == ("exhausted",):
        # The call cap stopped the arm after it broke the calls checks its
        # issues name (#77): the record shows the cap, max_calls calls or more
        # than 2,028 events, and owes nothing it could not finish.
        if (
            row.outcome != "Failed"
            or row.metrics
            or not row.issues[:-1]
            or row.issues[:-1] != _exhausted(plan, row.events)
            or (
                sum(e.kind == "call" for e in row.events) != plan.max_calls
                and len(row.events) <= 2028
            )
        ):
            raise ValueError(
                "An exhausted arm is Failed for the calls checks it broke, without "
                "metrics, after the call cap stopped it"
            )
        return
    if row.issues in incomplete:
        if row.outcome != incomplete[row.issues] or row.metrics:
            raise ValueError("Invalid incomplete result")
        if row.issues == ("deadline",) and legacy:
            raise ValueError("Legacy v1alpha1 records cannot contain deadline aborts")
        if row.issues == ("unhandled",) and (row.arm != "treatment" or not injected):
            raise ValueError("Unhandled signal requires an injected treatment arm")
        return
    if unfinished:
        raise ValueError("A completed arm cannot end before its selected injections")
    _verdict(row, plan, legacy, control)


def _attempts(row: Trial, plan: Experiment) -> tuple[bool, bool]:
    """Replay a v3 trace, where every injection and commit names its call.

    Returns whether the arm injected and whether a selected injection is still
    owed at the end. A call runs alone until it defers, sleeps or ends, so its
    injections follow it before any other call or commit; a deferred call can
    commit later, after calls it let pass, and so can a call that a delay put
    to sleep in a gather, once the clock reached its wake-up (ADR 0065). A fact
    that names a call must be anchored while that call could still run (#78).
    The request of a call that a late injection ended completes once, as that
    call, right before the call that makes it due or when the host settles
    (ADR 0064). A call that a redeliver injection hit records what each of its
    two deliveries did, one right after the other (ADR 0066).
    """
    schedule = _Schedule(plan, row.trial, row.arm == "treatment")
    reads = frozenset(f.operation for f in plan.faults if f.kind == "replace")
    # An arm that ended early can leave a custom handler unresolved: its
    # injection still claims to stop the call, and nobody knows what it did.
    ended = row.issues in (
        ("aborted",),
        ("deadline",),
        ("infrastructure",),
    ) or row.issues[-1:] == ("exhausted",)
    calls: dict[int, Event] = {}
    losses: dict[int, list[tuple[int, Fault]]] = {}
    # A call may commit while it is eligible: it is current or deferred, it has
    # recorded every selected injection, no injection ended it and it has not
    # committed yet. The current call holds the arm's lock; it ends when
    # another call starts or another call commits, unless it deferred.
    eligible: set[int] = set()
    deferred: set[int] = set()
    # Calls whose host code may still run, and where each stopped: a call runs
    # until its commit, its unknown effect or another call's event, unless it
    # deferred. A handler or a replacement still runs after a stopping
    # injection, so the injection does not end it.
    running: set[int] = set()
    ends: dict[int, int] = {}
    current = 0
    pending: list[int] = []
    owed: tuple[int, int] | None = None
    # The time of the commit whose response_loss is owed: the loss ends the
    # call with its commit, at once.
    committed_at: int | None = None
    injected = False
    # Calls whose deferral is recorded as applied while only notes, transitions
    # and their own injections have been recorded since: a deferral is applied
    # only if a mark or an event of another call happened while it held its
    # call. It holds the call after the call's last injection and before the
    # call ends, so a mark between the call's injections is no witness, and the
    # row cannot end before one.
    quiet: set[int] = set()
    # The exposure of each call's deferrals: they wait together, once.
    holds: dict[int, str | None] = {}
    # Outages (ADR 0030): the transitions the record owes next, in order, and
    # after transitions recorded before a call, how many there were.
    timed = plan.timed
    queue = schedule.opening()
    before = 0
    # The time a delay advanced the clock to, once the releases it passed are
    # recorded; whether the current call has injections to record before any
    # time can pass; and whether its next event must be the outage that fails
    # it.
    floor: int | None = None
    still = False
    strike = False
    # Delays at calls of a gather member (ADR 0065): the call sleeps on the
    # clock while the other members run, so it holds no lock until it wakes.
    # Each such call, until its next own event, with the time it wakes and the
    # injections it still owes; and whether one would wake past the clock's
    # limit.
    parked: dict[int, tuple[int, list[int]]] = {}
    beyond = False
    # Late requests (ADR 0064): each call a late injection ended and whose
    # request is still held, keyed by call number, with its rule index, the
    # later calls it still waits for or the time it is due; the exposure of
    # each late injection; the calls whose request completed; the call whose
    # completion runs, from the seq of its complete; and the completions
    # recorded at one point, with what was held and due there.
    held: dict[int, tuple[int, int | None, int | None]] = {}
    lates: dict[int, str | None] = {}
    finished: set[int] = set()
    completing = 0
    since = 0
    windows: dict[int, tuple[int, int]] = {}
    group: list[int] = []
    group_held: list[int] = []
    group_due: list[int] = []
    group_time = 0
    # Redeliveries (ADR 0066): the exposure of each call's redeliver
    # injection, and the call whose second delivery may record what it did
    # next.
    again: dict[int, str | None] = {}
    second = 0

    def leave() -> None:
        if current not in deferred:
            eligible.discard(current)

    def end(event: Event) -> None:
        for c in list(running):
            if c == event.call or (c != event.seq and c not in deferred):
                running.discard(c)
                ends[c] = event.seq

    def transition(event: Event, made: tuple[str, int, int]) -> None:
        kind, idx, at = made
        if (event.kind, event.rule, event.name, event.agent, event.time) != (
            kind,
            idx + 1,
            plan.faults[idx].domain,
            "perturb",
            at,
        ):
            raise ValueError("Outage transition does not match its schedule")

    def close(admitted: bool) -> None:
        """The completions recorded at one point are those the next call made
        due, or every held request when the host settled."""
        if group != group_held and not (admitted and group == group_due):
            raise ValueError(
                "Late requests complete before the call that makes them due, or "
                "all at once when the host settles, in admission order"
            )
        group.clear()

    for event in row.events:
        redelivery = event.kind in ("commit", "unknown") and event.call == second
        second = 0
        if (
            owed is not None
            and (event.kind, event.call) != ("inject", owed[0])
            and not redelivery
        ):
            raise ValueError("A selected response_loss must follow its commit")
        if owed is not None and timed and event.time != committed_at:
            raise ValueError("A response_loss is recorded at the time of its commit")
        if strike and (event.kind, event.call) != ("inject", current):
            raise ValueError("A call into a domain that is down fails at once")
        strike = False
        if timed:
            time = event.time or 0
            if time < schedule.clock:
                raise ValueError("Virtual time cannot run backwards")
            if floor is not None and not queue:
                if time < floor:
                    raise ValueError("A delay advances virtual time by its duration")
                schedule.clock, floor = floor, None
            # Only a delay or a custom effect can let time pass before a call
            # has recorded its injections.
            if still and not queue and time != schedule.clock:
                raise ValueError("Virtual time passed before a call's injection")
            due = schedule.due()
            if due is not None and due[0] <= time:
                # A timed release is recorded when the clock reaches it, before
                # anything else at that time.
                if queue or before:
                    raise ValueError("Outage transition does not match its schedule")
                transition(event, schedule.lapse(*due))
                continue
            if before and time != schedule.clock:
                raise ValueError("Outage transitions before a call must precede it")
            schedule.clock = time
            if queue:
                transition(event, queue.pop(0))
                if before:
                    before += 1
                continue
            if event.kind in ("outage", "release"):
                # The transitions of the window of the call that follows.
                made = schedule.entering() if not before else []
                if not made:
                    raise ValueError("Outage transition does not match its schedule")
                transition(event, made[0])
                queue, before = made[1:], 1
                continue
            if before and event.kind != "call":
                raise ValueError("Outage transitions before a call must precede it")
        if event.kind == "note":
            continue
        # A completion's own commit or unknown, and marks while it runs, keep
        # its window open (ADR 0064); any other event closes it, and any event
        # but another completion closes the completions recorded at one point.
        mine = bool(completing) and (
            event.kind == "mark"
            or (event.kind in ("commit", "unknown") and event.call == completing)
        )
        if completing and not mine:
            windows[completing] = (since, event.seq)
            completing = 0
        admission = group_time if group else (event.time or 0)
        if group and event.kind != "complete" and not mine:
            close(event.kind == "call")
        own = event.call if event.kind in ("inject", "commit", "unknown") else 0
        if event.kind in ("commit", "unknown") and own in quiet:
            raise ValueError(
                "A deferral recorded as applied needs a mark or another call's "
                "event before its call ends"
            )
        # A mark while the current call still owes an injection came before
        # that call's deferral began to wait.
        quiet &= {own, current} if event.kind == "mark" and pending else {own}
        if event.kind == "mark":
            queue = schedule.marked(event.name)
            continue
        if own in parked and owed is None:
            # A sleeping call resumes when the clock reaches its wake-up, with
            # the injections it still owes (ADR 0065).
            wake, owes = parked.pop(own)
            if (event.time or 0) < wake:
                raise ValueError("A delay advances virtual time by its duration")
            if pending or (owes and event.kind != "inject"):
                raise ValueError("Selected injection missing after its call")
            if event.kind == "inject":
                current, pending = own, owes
        if event.kind != "inject" and pending:
            raise ValueError("Selected injection missing after its call")
        if event.kind == "complete":
            # The request of a call that a late injection ended completes once,
            # as that call, after the calls before have ended.
            origin = calls.get(event.call)
            entry = held.get(event.call)
            if (
                origin is None
                or entry is None
                or (origin.name, origin.agent) != (event.name, event.agent)
                or event.rule != entry[0] + 1
                or (group and event.call < group[-1])
            ):
                raise ValueError(
                    "A complete names a request that a late injection holds, once, "
                    "in admission order"
                )
            if not group:
                # A gather delay can reorder injections, never admissions.
                ordered = sorted(held.items())
                group_held = [c for c, _ in ordered]
                group_time = event.time or 0
                group_due = [
                    c
                    for c, (_, left, at) in ordered
                    if left == 1 or (at is not None and at <= group_time)
                ]
            group.append(event.call)
            del held[event.call]
            finished.add(event.call)
            leave()
            end(event)
            current = 0
            completing, since = event.call, event.seq
            continue
        if event.kind == "call":
            if schedule.calls >= plan.max_calls or event.seq - before > 2029:
                raise ValueError("Recorded call exceeds the arm budget")
            if not before and schedule.entering():
                raise ValueError("Outage transition missing before a call")
            # Every held late request counts the call; one it makes due
            # completed before it.
            for c, (index, left, at) in held.items():
                if left == 1 or (at is not None and at <= admission):
                    raise ValueError(
                        "A late request completes before the call that makes it due"
                    )
                held[c] = (index, None if left is None else left - 1, at)
            before = 0
            leave()
            end(event)
            running.add(event.seq)
            current = event.seq
            calls[current] = event
            rules = schedule.enter(event.name, event.agent)
            # A call into a domain that is down fails before any rule acts.
            down = schedule.covering(event.name)
            if down is not None:
                pending, losses[current] = [down], []
                strike = True
            else:
                pending = [i for i, f in rules if f.kind != "response_loss"]
                losses[current] = [
                    (i, f) for i, f in rules if f.kind == "response_loss"
                ]
            still = bool(pending)
            eligible.add(current)
        elif event.kind in ("commit", "unknown") and mine:
            # What a completing request did: no response_loss follows it, and
            # it ends no other call.
            origin = calls[event.call]
            if (origin.name, origin.agent) != (event.name, event.agent):
                raise ValueError("Commit must match an open call")
            windows[completing] = (since, event.seq)
            completing = 0
        elif event.kind in ("commit", "unknown"):
            # An unknown effect ends its call where a commit would, but no
            # response_loss follows it.
            target = calls.get(event.call)
            if (
                target is None
                or (event.call not in eligible and not redelivery)
                or (target.name, target.agent) != (event.name, event.agent)
                or event.name in reads
            ):
                raise ValueError("Commit must match an open call")
            if redelivery and again[event.call] != "applied":
                raise ValueError(
                    "A redeliver injection is applied when its second delivery ran"
                )
            if current != event.call:
                leave()
            end(event)
            eligible.discard(event.call)
            current = 0
            if event.call in again and not redelivery:
                # The second delivery records what it did right after the
                # first.
                second = event.call
            lost = schedule.lost(losses[event.call]) if event.kind == "commit" else None
            if lost is not None:
                owed, committed_at = (event.call, lost), event.time
        else:
            index = integer(event.rule, 1, len(plan.faults)) - 1
            fault = plan.faults[index]
            expected: int | None
            source: Event | None
            if owed is not None:
                expected, source = owed[1], calls[owed[0]]
            else:
                expected = pending.pop(0) if pending else None
                source = calls.get(current)
            if (
                source is None
                or event.call != source.seq
                or expected != index
                or source.agent != event.agent
                or fault.kind != event.name
                or event.stop != _ENDS.get(fault.kind, event.stop)
                or (
                    fault.kind == "replace"
                    and event.stop != (event.exposure == "applied")
                )
                or event.exposure not in _EXPOSURES.get(fault.kind, _CUSTOM)
                or (
                    event.stop
                    and event.exposure != "applied"
                    and fault.kind != "late"
                    and not (
                        ended
                        and fault.kind not in _EXPOSURES
                        and event.exposure == "unknown"
                    )
                )
            ):
                raise ValueError("Injection does not match schedule or phase")
            schedule.hits[index] += 1
            injected = True
            owed = None
            if fault.kind == "late":
                held[source.seq] = (
                    index,
                    fault.calls,
                    None if fault.ms is None else (event.time or 0) + fault.ms,
                )
                lates[source.seq] = event.exposure
            if fault.kind == "outage":
                queue = schedule.struck(index)
            if fault.kind == "redeliver":
                again[source.seq] = event.exposure
            elif (
                event.stop
                and fault.kind != "response_loss"
                and again.get(source.seq) == "applied"
            ):
                raise ValueError(
                    "A redeliver injection is applied when its second delivery ran"
                )
            if timed and fault.kind == "delay" and source.gather:
                # The call sleeps while the other members run, and the clock
                # passes the releases on the way when it advances.
                wake = schedule.clock + int(fault.ms or 0)
                parked[source.seq] = (wake, pending[:])
                beyond = beyond or wake > CLOCK_LIMIT
                pending.clear()
                deferred.add(source.seq)
                if current == source.seq:
                    current = 0
            elif timed and fault.kind == "delay":
                # The delay advanced the clock at once, recording the releases
                # it passed at their own times.
                start = schedule.clock
                floor = start + int(fault.ms or 0)
                if floor <= CLOCK_LIMIT:
                    while (due := schedule.due()) is not None and due[0] <= floor:
                        queue.append(schedule.lapse(*due))
                    schedule.clock = start
            if fault.kind == "defer":
                # Only another member of its gather can go first (R-GATHER-2).
                if event.exposure == "applied" and not source.gather:
                    raise ValueError("A defer is applied only at a call in a gather")
                deferred.add(source.seq)
                if holds.setdefault(source.seq, event.exposure) != event.exposure:
                    raise ValueError(
                        "The deferrals of a call wait together, so they record one "
                        "exposure"
                    )
                if event.exposure == "applied":
                    quiet.add(source.seq)
            if event.stop:
                pending.clear()
                eligible.discard(source.seq)
                if current == source.seq:
                    current = 0
            # A custom handler may wait on the clock inside the operation.
            still = bool(pending) and fault.kind in _EXPOSURES
    if quiet:
        raise ValueError(
            "A deferral recorded as applied needs a mark or another call's event "
            "after its call's injections"
        )
    if completing:
        windows[completing] = (since, 2049)
    if group and not ended:
        close(False)
    for c, exposure in lates.items():
        if (exposure == "applied") != (c in finished):
            raise ValueError(
                "A late injection is applied exactly when its request completed"
            )
    for fact in row.facts:
        start, stop = windows.get(fact.call, (0, 0))
        if fact.call and (
            fact.call not in calls
            or (
                fact.anchor >= ends.get(fact.call, 2049)
                and not start <= fact.anchor < stop
            )
        ):
            raise ValueError("A fact names a call that could not run at its anchor")
    # A delay past the clock's limit stops the arm at once.
    if ((floor is not None and floor > CLOCK_LIMIT) or beyond) and row.issues != (
        "aborted",
    ):
        raise ValueError(
            "A delay past the clock's limit ends its arm as Aborted at the delay"
        )
    owing = any(owes for _, owes in parked.values())
    immediate = owed is not None or bool(queue) or bool(before)
    unfinished = bool(pending) or immediate or owing
    if unfinished and row.issues == ("unhandled",):
        # A gather finishes before raising (R-GATHER-4). A signal outside
        # it can instead cancel a separate child's delay (ADR 0043), never
        # split a commit from its loss or interrupt an outage step.
        gathered = owing or bool(pending and calls[current].gather)
        delayed = (
            not pending
            or next(
                (
                    e.name
                    for e in reversed(row.events)
                    if e.kind == "inject" and e.call == current
                ),
                None,
            )
            == "delay"
        )
        if (
            immediate
            or not delayed
            or not any(
                e.kind == "inject"
                and e.stop
                and e.name != "replace"
                and (not gathered or not calls[e.call].gather)
                for e in row.events
            )
        ):
            raise ValueError(
                "An unhandled signal cannot leave a required injection or outage step unfinished"
            )
    return injected, unfinished


# What each effect may record that it did. A built-in effect that ends the call
# or waits is applied; a deferral is applied only when another call went first;
# a custom effect that its handler continued is whatever its adapter reported,
# or unknown. The runtime attests deferrals and reports; readers check the set.
_EXPOSURES = {
    "fail": ("applied",),
    "timeout": ("applied",),
    "replace": ("applied", "ineffective"),
    "response_loss": ("applied",),
    "delay": ("applied",),
    "defer": ("applied", "ineffective"),
    "outage": ("applied",),
    "late": ("applied", "ineffective"),
    "redeliver": ("applied", "ineffective"),
}
_CUSTOM = ("applied", "ineffective", "unknown")

# Whether a built-in effect ends the call it is injected into. A custom effect
# ends it when its handler returns "fail", and a replace unless its replacement
# changed nothing (ADR 0073).
_ENDS = {
    "fail": True,
    "timeout": True,
    "response_loss": True,
    "delay": False,
    "defer": False,
    "outage": True,
    "late": True,
    "redeliver": False,
}


def _trace(
    row: Trial, plan: Experiment, owners: dict[int, int] | None = None
) -> tuple[bool, bool]:
    """Replay a v1 or v1alpha1 trace; returns what ``_attempts`` returns.
    For distillation, also identify the call of each injection, including a
    lost response of a deferred write."""
    schedule = _Schedule(plan, row.trial, row.arm == "treatment")
    reads = frozenset(f.operation for f in plan.faults if f.kind == "replace")
    call = None
    committed_call = None
    last_commit = None
    pending: list[int] = []
    loss = None
    injected = False
    # A call that `defer` let other calls pass can commit after them. `held`
    # keeps such calls, oldest first, with the response_loss each selected.
    deferred = False
    held: list[tuple[Event, int | None]] = []
    # The engine records a selected response_loss right after the commit it follows.
    owed_loss = False
    owed_rule: int | None = None
    for position, event in enumerate(row.events):
        if owed_loss and not (
            event.kind == "inject"
            and 1 <= event.rule <= len(plan.faults)
            and plan.faults[event.rule - 1].kind == "response_loss"
        ):
            raise ValueError("A selected response_loss must follow its commit")
        if event.kind == "note":
            pass
        elif event.kind == "mark":
            schedule.marks.add(event.name)
        elif event.kind == "call":
            if pending:
                raise ValueError("Selected injection missing after its call")
            if schedule.calls >= plan.max_calls or event.seq > 2029:
                raise ValueError("Recorded call exceeds the arm budget")
            if call and deferred:
                held.append((call, loss))
            call, deferred = event, False
            rules = schedule.enter(event.name, event.agent)
            pending = [i for i, f in rules if f.kind != "response_loss"]
            loss = next((i for i, f in rules if f.kind == "response_loss"), None)
        elif event.kind == "commit":
            if pending:
                raise ValueError("Commit must match a call")
            if event.name in reads:
                raise ValueError("Commit cannot follow a read operation")
            if call and deferred:
                held.append((call, loss))
                call = None
            # The record does not name the call that committed. A selected
            # response_loss follows its commit at once, so the next event tells
            # which selection the committing call made. Calls with the same
            # operation, agent and selection are interchangeable; the current
            # call goes first because a held call it passed can still commit.
            following = (
                row.events[position + 1] if position + 1 < len(row.events) else None
            )
            wanted = (
                following.rule - 1
                if following is not None
                and following.kind == "inject"
                and 1 <= following.rule <= len(plan.faults)
                and plan.faults[following.rule - 1].kind == "response_loss"
                else None
            )
            same = call is not None and (call.name, call.agent) == (
                event.name,
                event.agent,
            )
            candidates = [
                n
                for n, (c, _) in enumerate(held)
                if (c.name, c.agent) == (event.name, event.agent)
            ]
            if same and (
                loss == wanted or not any(held[n][1] == wanted for n in candidates)
            ):
                committed_call = call
                call, owed_rule = None, loss
            else:
                match = next(
                    (n for n in candidates if held[n][1] == wanted),
                    candidates[0] if candidates else None,
                )
                if match is None:
                    raise ValueError("Commit must match a call")
                # An intervening non-deferred call must have finished before a held call resumed.
                call = None
                committed_call, owed_rule = held.pop(match)
            owed_loss = owed_rule is not None
        elif event.kind == "inject":
            index = integer(event.rule, 1, len(plan.faults)) - 1
            fault = plan.faults[index]
            if fault.kind == "response_loss":
                source = last_commit
                expected_rule = owed_rule
            else:
                source = call
                expected_rule = pending.pop(0) if pending else None
            if (
                not source
                or expected_rule != index
                or source.agent != event.agent
                or fault.kind != event.name
            ):
                raise ValueError("Injection does not match schedule or phase")
            if owners is not None:
                owner = committed_call if fault.kind == "response_loss" else call
                if owner is None:
                    raise ValueError("Injection has no call")
                owners[event.seq] = owner.seq
            schedule.hits[index] += 1
            injected = True
            if fault.kind == "response_loss":
                owed_loss, owed_rule = False, None
            if fault.kind == "defer":
                deferred = True
            if fault.kind in ("fail", "timeout", "replace"):
                pending.clear()
                call, deferred = None, False
        last_commit = event if event.kind == "commit" else None
    return injected, bool(pending) or owed_loss


def _verdict(
    row: Trial,
    plan: Experiment,
    legacy: bool,
    control: tuple[Fact, ...] | None = None,
) -> None:
    _, expected = evaluate(
        plan,
        row.events,
        row.metrics,
        treatment=row.arm == "treatment",
        facts=row.facts,
        control=control,
    )
    declared = []
    seen_miss = False
    last_check = 0
    last_miss = 0
    for position, issue in enumerate(row.issues, 1):
        if issue == "diverged" and position == len(row.issues):
            declared.append(issue)
            continue
        kind, _, suffix = issue.partition("-")
        if kind not in ("miss", "unexposed", "check", "missing"):
            raise ValueError("Unrecognized issue")
        rule = kind in ("miss", "unexposed")
        count = len(plan.faults) if rule else len(plan.checks)
        number = int(suffix)
        if rule:
            if row.arm != "treatment" or number > count or number <= last_miss:
                raise ValueError(f"Invalid or out-of-order issue {issue}")
            seen_miss = True
            last_miss = number
        else:
            if seen_miss or number <= last_check:
                raise ValueError(
                    f"Duplicate, conflicting or out-of-order issue {issue}"
                )
            # 0.1.0 numbered unnamed evaluators after the checks; only legacy records may refer past them.
            if number > count and (not legacy or number > 256):
                raise ValueError(f"Issue {issue} refers to no declared rule or check")
            last_check = number
        # Evaluator verdicts are attested by the host that ran them.
        if rule or (number <= count and plan.checks[number - 1].kind != "evaluator"):
            declared.append(issue)
    status = (
        "Failed"
        if any(i.startswith("check-") for i in row.issues)
        else "Inconclusive"
        if any(i.startswith("missing-") or i == "diverged" for i in row.issues)
        else "Not Exercised"
        if row.issues
        else "Passed"
    )
    if tuple(declared) != expected or status != row.outcome:
        raise ValueError("Verdict does not match recorded checks and injections")


def _within_structure(data: bytes) -> None:
    """Reject input with more JSON containers or values than any valid record has,
    before decoding: a small file of empty objects would otherwise cost GBs."""
    rows, events = 200, 2048
    # Manifest values are free text, so each of their characters may be a brace,
    # a bracket or a comma.
    text = 40 * 128
    # Declared facts (ADR 0026): 32 declarations with six ranges each, four
    # role lists in each of 32 checks, and per row 64 facts of 10 fields and 32
    # decisions of at most 4.
    declared = 32 * 6 + 32 * 4
    facts, decisions = 64, 32
    # A script adds an array and up to 256 unordered groups or errors per arm.
    script = 2 * (1 + 256)
    objects = 64 + 32 + text + script + rows * (events + 2 + facts + decisions)
    arrays = 64 + declared + text + script + rows * 4
    # Per row: 9 per event (8 between the fields of a timed v3 injection,
    # 1 after it), 7 between fields, 48 between at most 49 issues, 255 between
    # metrics, and 10 per fact and 4 per decision.
    values = (
        8192
        + 32 * 64
        + text
        + script * 16
        + rows * (events * 9 + 323 + facts * 10 + decisions * 4)
    )
    if (
        data.count(b"{") > objects
        or data.count(b"[") > arrays
        or data.count(b",") > values
    ):
        raise ValueError("Record has more entries than a valid record can have")


# The most a reader reads of a record, which also bounds a search (#62): all
# of it for a perturb.dev/v3 record or explore.json, V1_RECORD_LIMIT for
# a v1 or v1alpha1 record, whose densest form has fewer values per event (#74).
RECORD_LIMIT = _SEARCHED
V1_RECORD_LIMIT = 96 * 1024 * 1024


def _bounded_read(path: Path, what: str) -> bytes:
    with path.open("rb") as stream:
        # Read in chunks: one read of the whole limit would allocate 128 MiB
        # for every record, however small.
        buffer = bytearray()
        while chunk := stream.read(min(1 << 20, RECORD_LIMIT + 1 - len(buffer))):
            buffer += chunk
    if len(buffer) > RECORD_LIMIT:
        raise ValueError(f"{what} too large")
    return bytes(buffer)


def _refuse_preview(document: dict[str, object]) -> None:
    """Refuse evidence of the preview of v3, which no later version reads
    (ADR 0092), before anything else it states."""
    if document.get("apiVersion") == PREVIEW:
        raise ValueError(PREVIEW_EVIDENCE)


def read_record(path: Path) -> Run:
    data = _bounded_read(path, "Record")
    _within_structure(data)
    document = decode(data.decode())
    _refuse_preview(document)
    if len(data) > V1_RECORD_LIMIT and document.get("apiVersion") != V3:
        raise ValueError(f"Record too large: only a {V3} record may exceed 96 MiB")
    return _read_document(document)


def _recorded_turns(events: tuple[Event, ...], model: str) -> tuple[RecordedTurn, ...]:
    turns = []
    for tools in _model_turns(events, model):
        if tools is None:
            turns.append(RecordedTurn((), error="provider"))
            continue
        unordered = any(tool.gather for tool in tools)
        names = tuple(tool.name for tool in tools)
        turns.append(
            RecordedTurn(tuple(sorted(names)) if unordered else names, unordered)
        )
    return tuple(turns)


def distill(path: Path, trial: int, *, model: str = "model") -> Experiment:
    """Verify a run record and distill a non-passing treatment into an offline
    definition. Keep only the redacted design, exact treatment fault sites
    and the model decisions of both arms."""
    record = read_record(path)
    if record.api_version not in (VERSION, V3):
        raise ValueError("Distillation needs a v1 or v3 run record")
    plan = record.design
    integer(trial, 1, plan.trials)
    label(model)
    row = next(
        (r for r in record.results if r.trial == trial and r.arm == "treatment"),
        None,
    )
    if (
        row is None
        or row.outcome not in ("Failed", "Inconclusive")
        or row.issues == ("unhandled",)
        or row.issues[-1:] == ("exhausted",)
        or any(i.startswith(("miss-", "unexposed-")) for i in row.issues)
    ):
        raise ValueError(
            "Distill a non-passing treatment that reached a decision with "
            "every rule applied"
        )
    events = row.events
    if record.api_version == VERSION:
        owners: dict[int, int] = {}
        _trace(row, plan, owners)
        events = tuple(
            replace(e, call=owners[e.seq]) if e.kind == "inject" else e for e in events
        )
    counts: dict[tuple[str, str], int] = {}
    invocations: dict[int, int] = {}
    faults = []
    for event in events:
        if event.kind == "call":
            key = (event.name, event.agent)
            counts[key] = counts.get(key, 0) + 1
            invocations[event.seq] = counts[key]
        elif event.kind == "inject" and event.exposure in (None, "applied"):
            fault = plan.faults[event.rule - 1]
            if fault.kind == "outage":
                raise ValueError("An outage cannot be placed on one invocation")
            call = events[event.call - 1]
            faults.append(
                Fault(
                    call.name,
                    fault.kind,
                    call.agent,
                    invocation=invocations[call.seq],
                    ms=fault.ms,
                    value=fault.value,
                    calls=fault.calls,
                )
            )
    if not 1 <= len(faults) <= 16:
        raise ValueError("Distill a treatment with 1..16 applied injections")
    turns = _recorded_turns(events, model)
    if not any(turn.error is None for turn in turns):
        raise ValueError("The treatment has no answered model request")
    control = next(r for r in record.results if r.trial == trial and r.arm == "control")
    distilled = replace(
        plan,
        api_version=V3,
        trials=1,
        faults=tuple(faults),
        sampling="scripted",
        tolerance=None,
        confidence=None,
        script=RecordedScript(model, _recorded_turns(control.events, model), turns),
    )
    if record.registered is not None:
        _fits(distilled, record.registered)
    else:
        Experiment.parse(
            distilled.definition(), custom=frozenset(f.kind for f in faults)
        )
    return distilled


def _read_document(
    document: dict[str, object],
    controls: bool = False,
    registered: Registered | None = None,
) -> Run:
    """Read a run record; with ``controls``, one of control arms only, as an
    exploration's baseline holds (#54). An exploration's rows pass the
    ``registered`` it read and fitted to its design."""
    version = document.get("apiVersion")
    if version not in (VERSION, LEGACY, V3):
        raise ValueError("Unsupported record version")
    legacy = version == LEGACY
    attempts = version == V3
    # 1.0.0 wrote v1 records without the derived verdict; 1.1 always writes it.
    obj = _fields(
        document,
        "apiVersion name target variant results design"
        + ("" if legacy else " manifest")
        + (" registered" if attempts and registered is None else ""),
        "" if legacy else "verdict" + (" assurance" if attempts else ""),
    )
    fit = attempts and registered is None
    if fit:
        registered = _read_registered(obj["registered"])
    design = _fields(
        obj["design"],
        "apiVersion name target hypothesis seed trials faults checks max_calls"
        + ("" if legacy else " deadline_ms"),
        "facts profile sampling tolerance confidence domains script"
        if attempts
        else "",
    )
    # A v3 design may name only the custom kinds its record registered.
    kinds = (
        frozenset(registered.kinds)
        if registered is not None
        else frozenset(
            label(f.get("kind"))
            for f in _items(design["faults"], 16)
            if isinstance(f, dict)
        )
    )
    plan = Experiment.parse(design, custom=kinds)
    if plan.definition(version) != design or (
        plan.name,
        plan.target,
        plan.hypothesis,
    ) != (
        obj["name"],
        obj["target"],
        "redacted",
    ):
        raise ValueError("Record and design must match")
    if fit and registered is not None:
        _fits(plan, registered)
    provenance = {} if legacy else _read_manifest(obj["manifest"])
    rows: list[Trial] = []
    arm: Literal["control", "treatment"] = "control"
    number = 1
    # Rows keep facts for declared facts or a profile (ADR 0026, ADR 0028).
    evidence = bool(plan.facts) or plan.profile is not None
    for raw in _items(obj["results"], 200):
        row = _fields(
            raw,
            "trial arm outcome issues metrics events"
            + (" facts decisions" if evidence else ""),
        )
        if (
            integer(row["trial"], 1, 100) != number
            or row["arm"] != arm
            or (rows and rows[-1].outcome in ("Aborted", "Infrastructure Error"))
        ):
            raise ValueError("Invalid pair order")
        events: list[Event] = []
        trace = row["events"]
        if not isinstance(trace, list) or len(trace) > 2048:
            raise ValueError("Invalid trace length")
        for seq, raw_event in enumerate(trace, 1):
            named = raw_event.get("kind") if isinstance(raw_event, dict) else None
            owner = attempts and named in ("inject", "commit", "unknown", "complete")
            event = _fields(
                raw_event,
                "seq kind name agent rule"
                + (" call" if owner else "")
                + (" stop exposure" if owner and named == "inject" else "")
                + (" time" if plan.timed else ""),
                "gather" if attempts and named == "call" else "",
            )
            kind = label(event["kind"])
            if (
                kind
                not in (
                    "call",
                    "commit",
                    "mark",
                    "inject",
                    "note",
                    "unknown",
                    "outage",
                    "release",
                    "complete",
                )
                or (kind == "note" and legacy)
                or (kind in ("unknown", "complete") and not attempts)
                or (kind in ("outage", "release") and not plan.timed)
                or integer(event["seq"], 1, 2048) != seq
            ):
                raise ValueError("Invalid event sequence")
            # Written only for a call inside a gather with another member.
            if event.get("gather", True) is not True:
                raise ValueError("A call states gather only when it was in one")
            rule = (
                integer(event["rule"], 1, 16)
                if kind in ("inject", "outage", "release", "complete")
                else integer(event["rule"], 0, 0)
            )
            if rule and arm == "control":
                raise ValueError("Control cannot contain injections")
            call = integer(event["call"], 1, seq - 1) if owner else 0
            stop = event.get("stop") if owner and kind == "inject" else None
            if owner and kind == "inject" and not isinstance(stop, bool):
                raise ValueError("An injection states whether it ended its call")
            exposure = event.get("exposure") if owner and kind == "inject" else None
            if owner and kind == "inject" and exposure not in _CUSTOM:
                raise ValueError("An injection states what it did to its call")
            if call and events[call - 1].kind != "call":
                raise ValueError("An injection or commit must name a call event")
            events.append(
                Event(
                    seq,
                    kind,
                    label(event["name"]),
                    label(event["agent"]),
                    rule,
                    call,
                    stop if isinstance(stop, bool) else None,
                    exposure if isinstance(exposure, str) else None,
                    "gather" in event,
                    integer(event["time"], 0, CLOCK_LIMIT) if plan.timed else None,
                )
            )
        status, issues, metrics = row["outcome"], row["issues"], row["metrics"]
        if (
            not isinstance(status, str)
            or status not in _STATUS
            or not isinstance(metrics, dict)
            or len(metrics) > MAX_METRICS
            or not isinstance(issues, list)
            or any(
                not isinstance(i, str)
                or not re.fullmatch(
                    r"(?:check|missing|miss|unexposed)-[1-9][0-9]*|unhandled|aborted|deadline|infrastructure|exhausted|diverged",
                    i,
                )
                for i in issues
            )
            or bool(issues) == (status == "Passed")
        ):
            raise ValueError("Invalid verdict or evidence")
        if (
            status == "Passed"
            and arm == "treatment"
            and not any(e.rule for e in events)
        ):
            raise ValueError("A passing treatment needs injection evidence")
        # A row that ended without a decision keeps no facts, as no metrics;
        # every other row states the decisions its facts give.
        terminal = (
            status in ("Aborted", "Infrastructure Error")
            or issues == ["unhandled"]
            or issues[-1:] == ["exhausted"]
        )
        # A profile's operations are the registered ones, so this holds a
        # profiled row to its profile too.
        if registered is not None and any(
            (e.kind == "call" and e.name not in registered.operations)
            or (
                e.kind in ("commit", "unknown")
                and registered.operations.get(e.name) != "write"
            )
            for e in events
        ):
            raise ValueError(
                "A row calls only registered operations, and only a registered "
                "write commits or leaves its effect unknown"
            )
        facts = read_facts(plan, row["facts"], len(events)) if evidence else ()
        if terminal and facts:
            raise ValueError("A row that ended without a decision keeps no facts")
        # A treatment follows the passing control of its trial.
        control = rows[-1].facts if arm == "treatment" else None
        expected = () if terminal else decide(plan, facts, control, tuple(events))
        decisions = read_decisions(row["decisions"], len(expected)) if evidence else ()
        if decisions != expected:
            raise ValueError("The decisions differ from what the row's facts show")
        rows.append(
            Trial(
                number,
                arm,
                next(k for k in _STATUS if k == status),
                tuple(issues),
                {label(k): integer(v, 0, 1000000) for k, v in metrics.items()},
                tuple(events),
                facts=facts,
                decisions=decisions,
            )
        )
        _verify(rows[-1], plan, legacy, control)
        if arm == "control" and status == "Passed" and not controls:
            arm = "treatment"
        else:
            number += 1
            arm = "control"
    if arm == "treatment":
        raise ValueError("Missing treatment")
    if rows[-1].trial > plan.trials or (
        rows[-1].trial != plan.trials
        and rows[-1].outcome not in ("Infrastructure Error", "Aborted")
    ):
        raise ValueError("Incomplete run: expected all planned trials")
    record = Run(
        label(obj["name"]),
        label(obj["target"]),
        label(obj["variant"]),
        tuple(rows),
        plan,
        provenance,
        version,
        registered,
    )
    if "verdict" in obj and obj["verdict"] != record.verdict:
        raise ValueError("The recorded verdict does not match the evidence")
    # Compared as JSON text, so that true does not stand for 1 (ADR 0027).
    assurance = record.assurance
    if ("assurance" in obj) != (assurance is not None) or (
        assurance is not None
        and json.dumps(obj["assurance"], sort_keys=True)
        != json.dumps(assurance, sort_keys=True)
    ):
        raise ValueError("The recorded assurance does not match the evidence")
    return record


def _read_manifest(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or len(raw) > 40:
        raise ValueError("Invalid manifest")
    return {label(k): text(v, 128) for k, v in raw.items()}


def _read_registered(raw: object) -> Registered:
    """What a perturb.dev/v3 record says the host registered, in ordinal
    order (ADR 0052). :func:`_fits` then checks each name, capability, phase
    and count as the runtime checked them when it ran."""
    obj = _fields(raw, "operations kinds")
    operations, kinds = obj["operations"], obj["kinds"]
    if not isinstance(operations, dict) or not isinstance(kinds, dict):
        raise ValueError("Registrations map operations and kinds")
    if list(operations) != sorted(operations) or list(kinds) != sorted(kinds):
        raise ValueError("Registrations are listed in ordinal order")
    return Registered(
        cast(dict[str, Capability], operations), cast(dict[str, CustomPhase], kinds)
    )


def _fits(plan: Experiment, registered: Registered) -> None:
    """Refuse registrations the runtime would have refused (a name that is not
    a label, an unknown capability or phase, a built-in kind, more than 256
    operations or 64 kinds) and a design they could not have run: a fault on
    an operation that was not registered, replace off a read, response_loss or
    a committed check off a write, a calls check on an operation, a domain
    member or a custom kind that was not registered, a profile's operations other than the registered ones, or
    two rules in one later phase of a call."""
    try:
        plan.validate(
            plan.target,
            registered.operations,
            custom=frozenset(registered.kinds),
            evaluators=frozenset(
                str(c.name) for c in plan.checks if c.kind == "evaluator"
            ),
            phases=registered.kinds,
        )
    except ValueError as refused:
        raise ValueError(
            f"The design does not fit what the record registered: {refused}"
        ) from None


def _within_exploration(data: bytes) -> None:
    """Reject input with more JSON containers or values than a valid
    exploration of its size has, before decoding. Allow for the 256 possible
    small unordered groups or errors per arm in addition to the search itself."""
    if (
        data.count(b"{") > len(data) // 32 + 64 + 2 * 256
        or data.count(b"[") > 8 * MAX_BUDGET + 128 + len(data) // 32
        or data.count(b",") > len(data) // 4 + 2 * MAX_BUDGET + 64
    ):
        raise ValueError("Exploration has more entries than a valid one can have")


def read_exploration(path: Path) -> Exploration:
    """Verify a perturb.dev/v3 ``explore.json`` and return its exploration.

    Each candidate's evidence must be a valid trace of its faults and agree with
    its verdict, treatments and exposures. The search is then replayed from the
    listed calls and the candidates' verdicts: the candidates must be the fault
    sets it proposes, in that order, and the boundary, completeness, verdict and
    findings must be the ones it derives. The calls each frontier lists must be
    those its arms made, with the gathers and commits their events show: the
    definition's controls for the first, an extended candidate's treatments
    (its evidence and its later trials) for the others. Only the registrations
    and the offers at each call are taken as the host declared them; the
    design, every row and every listed call must fit the registrations."""
    data = _bounded_read(path, "Exploration")
    _within_exploration(data)
    document = decode(data.decode())
    _refuse_preview(document)
    return _read_exploration(document)


def _list(value: object, maximum: int) -> list[object]:
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f"Expected an array with at most {maximum} elements")
    return value


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("Expected true or false")
    return value


def _choice(value: object, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"Expected one of {', '.join(choices)}")
    return value


_VERDICTS: tuple[Verdict, ...] = ("passed", "violation", "incomplete")
_CANDIDATE_VERDICTS: tuple[CandidateVerdict, ...] = (
    "passed",
    "violation",
    "incomplete",
    "ineffective",
)
_CAPABILITIES: dict[str, Capability] = {
    "read": "read",
    "write": "write",
    "call": "call",
}


def _verdict_of(value: object) -> Verdict:
    return next(v for v in _VERDICTS if v == _choice(value, _VERDICTS))


def _candidate_verdict_of(value: object) -> CandidateVerdict:
    chosen = _choice(value, _CANDIDATE_VERDICTS)
    return next(v for v in _CANDIDATE_VERDICTS if v == chosen)


def _shown(
    row: Trial, offers: dict[tuple[str, str, int], frozenset[str]]
) -> dict[int, _Facts]:
    """What a perturb.dev/v3 row shows about each of its calls, by
    sequence number: whether it was in a gather (``gather``) and whether it
    committed (the ``call`` of a ``commit`` event). The offers at the k-th
    invocation of an operation by an agent are the host's declaration."""
    commits = {e.call for e in row.events if e.kind == "commit"}
    counts: dict[tuple[str, str], int] = {}
    facts: dict[int, _Facts] = {}
    for e in row.events:
        if e.kind == "call":
            n = counts[e.name, e.agent] = counts.get((e.name, e.agent), 0) + 1
            fact = _Facts(e.gather, offers.get((e.name, e.agent, n), frozenset()))
            fact.committed = e.seq in commits
            facts[e.seq] = fact
    return facts


def _read_extension(
    raw: object,
    plan: Experiment,
    candidates: Sequence[Candidate],
    variant: str,
    extends: Callable[[int], bool],
    registered: Registered,
) -> Extension:
    obj = _fields(raw, "after rows")
    after = integer(obj["after"], 1, MAX_BUDGET)
    if plan.trials == 1 or not extends(after):
        raise ValueError("Only a candidate the search extended has later trials")
    candidate = candidates[after - 1]
    rows = _list(obj["rows"], 2 * (plan.trials - 1))
    numbers = [
        integer(row.get("trial") if isinstance(row, dict) else None, 2, plan.trials)
        for row in rows
    ]
    record = _read_document(
        {
            "apiVersion": V3,
            "name": plan.name,
            "target": plan.target,
            "variant": variant,
            "manifest": {},
            "results": [
                {**row, "trial": n - 1}
                for row, n in zip(rows, numbers, strict=True)
                if isinstance(row, dict)
            ],
            "design": replace(
                plan, faults=candidate.faults, trials=plan.trials - 1
            ).definition(),
        },
        registered=registered,
    )
    later = tuple(replace(row, trial=row.trial + 1) for row in record.results)
    if any(row.outcome != "Passed" for row in later):
        raise ValueError("A candidate that passed passed in every trial")
    # The document now holds every arm of the candidate, so its exposures are
    # what those arms show.
    arms = (*candidate.evidence, *later)
    size = len(candidate.faults)
    if (
        _exposures(arms, size) != candidate.exposures
        or _exposed(arms, size) != candidate.exposed
    ):
        raise ValueError("A candidate's exposures must be the ones its arms show")
    return Extension(after, later)


_ISSUE = re.compile(
    r"(check|missing|miss|unexposed)-([1-9][0-9]*)|unhandled|aborted|deadline|infrastructure"
    r"|exhausted|diverged"
)


def _issue(issue: str, checks: int, rules: int) -> bool:
    """Whether an arm of a candidate with that many checks and rules can show
    the issue: check-N and missing-N name a check, miss-N and unexposed-N a
    rule."""
    if (m := _ISSUE.fullmatch(issue)) is None:
        return False
    bound = checks if m[1] in ("check", "missing") else rules
    return m[1] is None or (len(m[2]) <= 2 and int(m[2]) <= bound)


def _read_candidate(
    raw: object,
    design: dict[str, object],
    plan: Experiment,
    custom: frozenset[str],
    variant: str,
    depth: int,
    registered: Registered,
) -> Candidate:
    obj = _fields(raw, "faults verdict treatments exposures exposed issues evidence")
    faults = Experiment.parse(
        {**design, "faults": _items(obj["faults"], depth)}, custom=custom
    ).faults
    verdict = _candidate_verdict_of(obj["verdict"])
    trials = plan.trials
    counts = _fields(obj["treatments"], "passed failed missed")
    treatments = Treatments(
        *(integer(counts[k], 0, trials) for k in ("passed", "failed", "missed"))
    )
    if (
        treatments.passed + treatments.failed + treatments.missed > trials
        or (verdict == "violation") != (treatments.failed > 0)
        or (verdict == "passed") != (treatments.passed == trials)
    ):
        raise ValueError("A candidate's treatments must agree with its verdict")
    exposures = []
    for item in _items(obj["exposures"], len(faults)):
        x = _fields(item, "applied ineffective unknown")
        exposures.append(
            Exposure(
                *(
                    integer(x[k], 0, trials)
                    for k in ("applied", "ineffective", "unknown")
                )
            )
        )
    if len(exposures) != len(faults) or any(
        x.applied + x.ineffective + x.unknown > trials for x in exposures
    ):
        raise ValueError("A candidate states one exposure per fault")
    exposed = integer(obj["exposed"], 0, min(x.applied for x in exposures))
    # A treatment that passed or failed had every rule applied, and one that
    # missed a rule did not (#62).
    if (
        treatments.passed + treatments.failed > exposed
        or exposed + treatments.missed > trials
    ):
        raise ValueError(
            "A candidate's exposed treatments must include every one that passed "
            "or failed and none that missed"
        )
    listed = _list(obj["issues"], 128)
    issues = tuple(
        i
        for i in listed
        if isinstance(i, str)
        and _issue(i, len(plan.checks), len(faults))
        and (i != "diverged" or plan.script is not None)
    )
    if len(set(issues)) != len(listed) or bool(issues) == (verdict == "passed"):
        raise ValueError("A candidate lists the issues of its arms that did not pass")
    # Every treatment changed nothing exactly when every issue is a rule that
    # never applied, every treatment missed and no injection stayed unknown;
    # a candidate is ineffective exactly then (#50).
    idle = (
        bool(issues)
        and all(i.startswith("unexposed-") for i in issues)
        and treatments == Treatments(0, 0, trials)
        and all(x.unknown == 0 for x in exposures)
    )
    if (verdict == "ineffective") != idle:
        raise ValueError(
            "A candidate is ineffective exactly when every treatment changed nothing"
        )
    rows = _list(obj["evidence"], 2)
    # Each row's trial must be an integer before they are compared, so a list,
    # a boolean or a decimal is refused as what it is, in every reader.
    numbers = [
        integer(row.get("trial") if isinstance(row, dict) else None, 1, trials)
        for row in rows
    ]
    if any(n != numbers[0] for n in numbers[1:]):
        raise ValueError("Evidence is the arms of one trial")
    evidence: tuple[Trial, ...] = ()
    if rows:
        trial = numbers[0]
        record = _read_document(
            {
                "apiVersion": V3,
                "name": plan.name,
                "target": plan.target,
                "variant": variant,
                "manifest": {},
                "results": [
                    {**row, "trial": 1} for row in rows if isinstance(row, dict)
                ],
                "design": replace(plan, faults=faults, trials=1).definition(),
            },
            registered=registered,
        )
        evidence = tuple(replace(row, trial=trial) for row in record.results)
    size, blockers = len(faults), _blockers(plan)
    treated = [row for row in evidence if row.arm == "treatment"]
    shown = [i for row in evidence if row.outcome != "Passed" for i in row.issues]
    passing = bool(evidence) and evidence[0].trial == 1 and len(treated) == 1
    unchanged = passing and all(
        row.outcome == "Passed" if row.arm == "control" else _idle(row)
        for row in evidence
    )
    if (
        (verdict == "passed") != (passing and not shown)
        or (verdict == "violation")
        != any(_failed(row, size, blockers) for row in evidence)
        or (verdict == "incomplete" and evidence and not shown)
        or (verdict == "ineffective" and not unchanged)
        or not set(shown) <= set(issues)
    ):
        raise ValueError("A candidate's evidence must show its verdict")
    # The issues are listed as the arms showed them, trial by trial, so the
    # first trial's come first; with one trial the evidence holds every arm and
    # decides every count (#62).
    first = tuple(dict.fromkeys(shown))
    if (evidence and evidence[0].trial == 1 and issues[: len(first)] != first) or (
        evidence
        and trials == 1
        and (
            issues != first
            or treatments != _treatments(evidence, size, blockers)
            or tuple(exposures) != _exposures(evidence, size)
            or exposed != _exposed(evidence, size)
        )
    ):
        raise ValueError(
            "A candidate's counts and issues must be the ones its arms show"
        )
    effects = ("applied", "ineffective", "unknown")
    stated = [getattr(x, kind) for x in exposures for kind in effects]
    for row in treated:
        shown_exposures = _shown_exposures(row)
        counted = [
            int(shown_exposures.get(n) == kind)
            for n in range(1, size + 1)
            for kind in effects
        ]
        if any(a > b for a, b in zip(counted, stated, strict=True)):
            raise ValueError("A candidate's exposures must cover its evidence")
    if _exposed(treated, size) > exposed:
        raise ValueError("A candidate's exposures must cover its evidence")
    return Candidate(
        faults, verdict, issues, evidence, treatments, tuple(exposures), exposed
    )


def _read_call(raw: object, registered: Registered, plan: Experiment) -> SearchedCall:
    obj = _fields(
        raw,
        "after operation agent invocation ordinal capability committed concurrent "
        "offers",
        "phase",
    )
    kinds = registered.kinds
    offers = tuple(label(k) for k in _list(obj["offers"], len(kinds)))
    capability = _CAPABILITIES[_choice(obj["capability"], tuple(_CAPABILITIES))]
    committed = _flag(obj["committed"])
    operation = label(obj["operation"])
    if list(offers) != sorted(set(offers)) or not set(offers) <= set(kinds):
        raise ValueError("A call offers registered kinds, in ordinal order")
    if registered.operations.get(operation) != capability:
        raise ValueError("A listed call has its operation's registered capability")
    if committed and capability != "write":
        raise ValueError("Only a write commits")
    return SearchedCall(
        integer(obj["after"], 0, MAX_BUDGET),
        operation,
        label(obj["agent"]),
        integer(obj["invocation"], 1, plan.max_calls),
        integer(obj["ordinal"], 0, plan.max_calls),
        capability,
        committed,
        _flag(obj["concurrent"]),
        offers,
        _PHASES[_choice(obj["phase"], tuple(_PHASES))] if "phase" in obj else None,
    )


# The phases after which a call can take another effect (ADR 0066).
_PHASES: dict[str, CustomPhase] = {
    "admit": "admit",
    "dispatch": "dispatch",
    "response": "response",
}


def _read_exploration(document: dict[str, object]) -> Exploration:
    if document.get("apiVersion") != V3:
        raise ValueError(
            f"Only {V3} explorations record a boundary a reader can verify"
        )
    work = _bounded("work", document["work"], MAX_WORK) if "work" in document else None
    if "halt" in document and not isinstance(document["halt"], str):
        raise ValueError(_HALT_ERROR)
    try:
        stopped_at = (
            integer(document["stoppedAt"], 1, 999_999_999)
            if "stoppedAt" in document
            else None
        )
    except ValueError:
        raise ValueError(_HALT_ERROR) from None
    obj = _fields(
        document,
        "apiVersion name target variant depth budget control complete verdict "
        "candidates findings varied boundary design registered manifest",
        "work halt stoppedAt",
    )
    registered = _read_registered(obj["registered"])
    kinds = tuple(registered.kinds)
    design = _fields(
        obj["design"],
        "apiVersion name target hypothesis seed trials faults checks max_calls "
        "deadline_ms",
        "facts profile sampling tolerance confidence domains script",
    )
    plan = Experiment.parse(design, custom=frozenset(kinds))
    if plan.sampling == "independent":
        raise ValueError(_SAMPLED)
    if plan.profile is not None:
        raise ValueError(_PROFILED)
    if (
        plan.api_version != V3
        or _ordered(plan.definition()) != design
        or (plan.name, plan.target, plan.hypothesis)
        != (obj["name"], obj["target"], "redacted")
    ):
        raise ValueError("Exploration and design must match")
    _fits(plan, registered)
    manifest = _read_manifest(obj["manifest"])
    boundary = _fields(
        obj["boundary"],
        "baseline extended calls alone eligible attempted passed violation "
        "incomplete ineffective exposed omitted",
    )
    alone = tuple(
        label(a) for a in _list(boundary["alone"], len(registered.operations))
    )
    ordered = list(alone) == sorted(set(alone))
    if not ordered or not set(alone) <= set(registered.operations):
        raise ValueError(
            "The operations a search tries alone are registered ones, each once, "
            "in ordinal order"
        )
    variant = label(obj["variant"])
    depth = integer(obj["depth"], 1, MAX_DEPTH)
    budget = integer(obj["budget"], 1, MAX_BUDGET)
    _flag(obj["complete"])
    first = _list(boundary["baseline"], 200)
    baseline: tuple[Trial, ...] = ()
    if first:
        baseline = _read_document(
            {
                "apiVersion": V3,
                "name": plan.name,
                "target": plan.target,
                "variant": variant,
                "manifest": {},
                "results": first,
                "design": plan.definition(),
            },
            controls=True,
            registered=registered,
        ).results
    controls = [row for row in baseline if row.arm == "control"]
    outcomes = {row.outcome for row in controls}
    control: Verdict = (
        "violation"
        if "Failed" in outcomes
        else "passed"
        if len(controls) == plan.trials and outcomes == {"Passed"}
        else "incomplete"
    )
    if _verdict_of(obj["control"]) != control:
        raise ValueError("The baseline must show the control's verdict")
    custom = frozenset(kinds)
    candidates = tuple(
        _read_candidate(c, design, plan, custom, variant, depth, registered)
        for c in _list(obj["candidates"], budget)
    )

    def extends(n: int) -> bool:
        if n == 0:
            return control == "passed"
        return (
            n <= len(candidates)
            and candidates[n - 1].verdict == "passed"
            and len(candidates[n - 1].faults) < depth
            and not any(_lone(f, plan, alone) for f in candidates[n - 1].faults)
        )

    extended = tuple(
        _read_extension(x, plan, candidates, variant, extends, registered)
        for x in _list(boundary["extended"], budget)
    )
    later = {x.after: x.rows for x in extended}
    if [x.after for x in extended] != [
        n for n in range(1, len(candidates) + 1) if plan.trials > 1 and extends(n)
    ]:
        raise ValueError(
            "The boundary holds the later trials of each candidate it extended, in order"
        )
    calls = tuple(
        _read_call(c, registered, plan)
        for c in _list(boundary["calls"], (budget + 1) * plan.max_calls)
    )
    varied = []
    # Each frontier's arms (a trial each) make at most max_calls calls apiece,
    # and only those of the control and the candidates extended over several
    # trials can vary (#62).
    for raw in _list(obj["varied"], (1 + len(extended)) * plan.trials * plan.max_calls):
        entry = _fields(raw, "after operation agent invocation trials")
        varied.append(
            VariedCall(
                integer(entry["after"], 0, MAX_BUDGET),
                label(entry["operation"]),
                label(entry["agent"]),
                integer(entry["invocation"], 1, plan.max_calls),
                integer(entry["trials"], 1, plan.trials - 1),
            )
        )
    afters = [c.after for c in calls]
    varied_afters = [v.after for v in varied]
    if (
        afters != sorted(afters)
        or varied_afters != sorted(varied_afters)
        or not all(extends(n) for n in {*afters, *varied_afters})
    ):
        raise ValueError(
            "Calls are listed after the control or a candidate that could extend, in order"
        )
    sites: dict[int, list[SearchedCall]] = {}
    for call in calls:
        sites.setdefault(call.after, []).append(call)
    others: dict[int, list[VariedCall]] = {}
    for v in varied:
        others.setdefault(v.after, []).append(v)
    # Rebuild each frontier from the arms that made it: the definition's
    # controls for the first, a candidate's treatments for the others. Their
    # events show which calls committed and which were in a gather; only the
    # offers, which no record shows, come from the listed calls.
    for n in range(0, len(candidates) + 1):
        if not extends(n):
            continue
        if n == 0:
            rows = controls
        else:
            arms = (*candidates[n - 1].evidence, *later.get(n, ()))
            rows = [r for r in arms if r.arm == "treatment"]
        offers = {
            (c.operation, c.agent, c.invocation): frozenset(c.offers)
            for c in sites.get(n, [])
        }
        every, some = _sites(
            [(r, _shown(r, offers)) for r in rows],
            registered.operations,
            registered.kinds,
            plan.timed,
        )
        if [
            SearchedCall(
                n,
                s.operation,
                s.agent,
                s.invocation,
                s.ordinal,
                s.capability,
                s.committed,
                s.concurrent,
                tuple(sorted(s.offers)),
                s.phase,
            )
            for s in every
        ] != sites.get(n, []) or [
            VariedCall(n, s.operation, s.agent, s.invocation, k) for s, k in some
        ] != others.get(n, []):
            raise ValueError(
                f"The calls listed after candidate {n} must be the ones its arms made"
                if n
                else "The calls listed after the control must be the ones it made"
            )

    search = _Search(_effects(plan, kinds, registered.kinds), frozenset(alone), work)

    def frontier(n: int, prefix: tuple[Fault, ...]) -> None:
        if n in sites:
            search.add(
                prefix,
                [
                    _Site(
                        c.operation,
                        c.agent,
                        c.invocation,
                        c.capability,
                        c.committed,
                        c.concurrent,
                        frozenset(c.offers),
                        c.ordinal,
                        c.phase,
                    )
                    for c in sites[n]
                ],
            )

    if control == "passed":
        frontier(0, ())
    for ran, candidate in enumerate(candidates, 1):
        proposal = search.next()
        if proposal is None:
            if search.cut:
                raise ValueError(_HALT_ERROR)
            raise ValueError(f"The search proposes no candidate {ran}")
        if candidate.faults != proposal:
            raise ValueError(
                f"Candidate {ran} is not the fault set the search proposes next"
            )
        search.ran(candidate.faults, candidate.verdict)
        if extends(ran):
            frontier(ran, candidate.faults)
    if stopped_at is not None and (
        stopped_at < search.examined or (work is not None and stopped_at >= work)
    ):
        raise ValueError(_HALT_ERROR)
    pending = search.drain(stopped_at=stopped_at)
    over = len(candidates) >= budget
    # A stop and the size of the record end a search alike; the document says
    # which (#62).
    omitted = boundary["omitted"]
    stated = omitted.get("size") if isinstance(omitted, dict) else None
    sized = not over and type(stated) is int and stated > 0
    halt = search.halt(control, baseline, pending, over, sized)
    if (
        (stopped_at is not None) != (search.cut == "stop")
        or ("halt" in obj) != (halt is not None)
        or obj.get("halt") != halt
        or obj["complete"] != (control == "passed" and halt is None)
    ):
        raise ValueError(_HALT_ERROR)
    exploration = Exploration(
        plan,
        variant,
        depth,
        budget,
        control,
        candidates,
        control == "passed" and halt is None,
        tuple(varied),
        _boundary_of(
            baseline,
            extended,
            calls,
            candidates,
            search,
            len(varied),
            pending if over else 0,
            0 if over or sized else pending,
            pending if sized else 0,
            alone=alone,
        ),
        registered=registered,
        manifest=manifest,
        work=work,
        halt=halt,
        stopped_at=stopped_at,
        examined=search.examined,
    )
    # Compare the serialized documents, not their values: 7.0, true and 7 are
    # equal as Python values but not as the integers the contract requires.
    if json.dumps(exploration.document(), sort_keys=True) != json.dumps(
        document, sort_keys=True
    ):
        if search.cut:
            raise ValueError(_HALT_ERROR)
        raise ValueError(
            "The exploration's boundary, completeness, verdict or findings "
            "differ from what its candidates show"
        )
    return exploration


_Z95 = 1.959963984540054


def _wilson(failures: int, n: int) -> tuple[float, float]:
    p = failures / n
    half = _Z95 * sqrt(p * (1 - p) / n + _Z95 * _Z95 / (4 * n * n))
    center, divisor = p + _Z95 * _Z95 / (2 * n), 1 + _Z95 * _Z95 / n
    return (
        0.0 if failures == 0 else (center - half) / divisor,
        1.0 if failures == n else (center + half) / divisor,
    )


class Statistics(TypedDict):
    planned: int
    treated: int
    suppressed: int
    evaluated: int
    failed: int
    excluded: int
    distinct: int
    failure_rate: float | None
    wilson95: list[float] | None


def _interval(runs: Sequence[Run], distinct: int, n: int) -> bool:
    """Whether the evaluable treatments are samples a Wilson interval can
    describe: as the definition declares (ADR 0027), else when their traces
    vary."""
    sampling = runs[0].design.sampling if runs else None
    if sampling is None:
        return distinct > 1
    return sampling == "independent" and n > 0


def _statistics(runs: Sequence[Run]) -> Statistics:
    rows = [r for run in runs for r in run.results if r.arm == "treatment"]
    complete = [r for run in runs for r in run.results if _evaluable(r, run)]
    planned = sum(run.design.trials for run in runs)
    n = len(complete)
    failures = sum(r.outcome == "Failed" for r in complete)
    distinct = len(
        {
            (
                r.events,
                tuple(sorted(r.metrics.items())),
                r.issues,
                r.facts,
                r.decisions,
            )
            for r in complete
        }
    )
    return {
        "planned": planned,
        "treated": len(rows),
        "suppressed": planned - len(rows),
        "evaluated": n,
        "failed": failures,
        "excluded": len(rows) - n,
        "distinct": distinct,
        "failure_rate": failures / n if n else None,
        "wilson95": list(_wilson(failures, n))
        if _interval(runs, distinct, n)
        else None,
    }


def statistics(run: Run) -> Statistics:
    """Treatment counts and the failure rate among evaluable treatments.

    ``suppressed`` counts planned treatments that never ran, because their control
    did not pass or the run stopped. ``excluded`` counts treatments that ran but
    cannot be evaluated. The Wilson interval assumes independent trials: it is
    reported when the definition declares independent sampling, never when it
    declares scripted trials, and otherwise when the treatments' traces vary.
    """
    return _statistics((run,))


MAX_POOL = 100


class Pool(TypedDict):
    runs: int
    seeds: list[int]
    verdicts: list[Verdict]
    verdict: Verdict
    statistics: Statistics
    warnings: list[str]
    assurance: NotRequired[Assurance]


def _pooled(runs: Sequence[Run]) -> tuple[Run, ...]:
    """The runs, checked to be samples of one system under one plan."""
    runs = tuple(runs)
    if not 1 <= len(runs) <= MAX_POOL:
        raise ValueError(f"Pool 1 to {MAX_POOL} records")
    design = replace(runs[0].design, seed=0)
    host = _host(runs[0])
    for run in runs[1:]:
        if replace(run.design, seed=0) != design:
            raise ValueError(
                "Pool records made with the same executable experiment definition; "
                "only the seed may differ"
            )
        if run.variant != runs[0].variant:
            raise ValueError("Pool records of one variant")
        if _host(run) != host:
            key = min(
                k
                for k in host.keys() | _host(run).keys()
                if host.get(k) != _host(run).get(k)
            )
            raise ValueError(
                f"Pool records of one system: the manifest entry {key} differs"
            )
        if run.registered != runs[0].registered:
            raise ValueError("Pool records of one system: the registrations differ")
    return runs


class Registrations(TypedDict):
    """Operations by capability and custom kinds by phase (ADR 0052)."""

    operations: dict[str, str]
    kinds: dict[str, str]


class RegisteredChange(TypedDict):
    """What the later side registered that the earlier did not (``added``)
    and the reverse (``removed``); a changed capability or phase is both."""

    added: Registrations
    removed: Registrations


def _registered_change(before: Registered, after: Registered) -> RegisteredChange:
    def only(a: Mapping[str, str], b: Mapping[str, str]) -> dict[str, str]:
        return {k: v for k, v in sorted(a.items()) if b.get(k) != v}

    return {
        "added": {
            "operations": only(after.operations, before.operations),
            "kinds": only(after.kinds, before.kinds),
        },
        "removed": {
            "operations": only(before.operations, after.operations),
            "kinds": only(before.kinds, after.kinds),
        },
    }


def _registered_lines(change: RegisteredChange) -> list[str]:
    return [
        f"  registered: {side} {what} {name} ({value})"
        for side in ("added", "removed")
        for what, field in (("operation", "operations"), ("kind", "kinds"))
        for name, value in change[side][field].items()  # type: ignore[literal-required]
    ]


def _host(run: Run) -> dict[str, str]:
    # The host's entries describe the system under test; perturb.* describe the SDK.
    return {k: v for k, v in run.manifest.items() if not k.startswith("perturb.")}


def _repeats(runs: Sequence[Run]) -> bool:
    # Draws depend on seed % 10000, so congruent seeds repeat every chance draw.
    residues = [run.design.seed % 10000 for run in runs]
    return len(set(residues)) < len(residues) and any(
        f.chance < 10000 for f in runs[0].design.faults
    )


def _cautions(sides: Sequence[Sequence[Run]], stats: Sequence[Statistics]) -> list[str]:
    warnings = []
    if any(
        r.outcome in ("Aborted", "Infrastructure Error")
        for side in sides
        for run in side
        for r in run.results
    ):
        warnings.append("stopped_early")
    if any(s["evaluated"] < s["planned"] for s in stats):
        warnings.append("attrition")
    if any(_repeats(side) for side in sides):
        warnings.append("repeated_seed")
    return warnings


def pool(
    runs: Sequence[Run], *, bound: int | None = None, confidence: int = 9500
) -> Pool:
    """Pool runs of one definition into one set of treatment statistics.

    The runs must share the executable design apart from the seed, the variant and
    the host's manifest entries, so that they sample one system under one plan.
    The counts are summed, ``distinct`` counts patterns across all runs, and the
    Wilson interval treats every evaluable treatment as an independent trial.
    ``verdict`` is the worst run's. ``warnings`` adds ``repeated_seed`` when runs
    share a seed and a fault fires by chance, because their draws then repeat.
    With ``bound``, ``assurance`` states whether the pool rules out a failure rate
    of ``bound`` basis points at ``confidence`` basis points, assuming independent
    trials. A definition that declares its sampling owns that gate (ADR 0027):
    ``bound`` is refused, independent trials are judged by the declared
    tolerance and the pool's ``verdict`` is the assurance's, and scripted trials
    get none. Runs whose seeds agree modulo 10,000 repeat their draws, so they
    never make an assurance pass.
    """
    if bound is None and confidence != 9500:
        raise ValueError("A confidence needs a bound")
    runs = _pooled(runs)
    plan = runs[0].design
    if plan.sampling is not None and bound is not None:
        raise ValueError(
            f"The definition declares {plan.sampling} sampling and so its own "
            "tolerance; pool it without a bound"
        )
    stats = _statistics(runs)
    verdicts = [run.verdict for run in runs]
    worst: Verdict = (
        "violation"
        if "violation" in verdicts
        else "incomplete"
        if "incomplete" in verdicts
        else "passed"
    )
    summary: Pool = {
        "runs": len(runs),
        "seeds": [run.design.seed for run in runs],
        "verdicts": verdicts,
        "verdict": worst,
        "statistics": stats,
        "warnings": _cautions([runs], [stats]),
    }
    residues = {run.design.seed % 10000 for run in runs}
    arms: list[Verdict] = [_arms(run) for run in runs]
    if plan.sampling == "independent":
        assurance = _assurance(
            plan.tolerance,
            plan.confidence,
            stats["planned"],
            stats["evaluated"],
            stats["failed"],
            None,
            "violation"
            if "violation" in arms
            else "incomplete"
            if "incomplete" in arms
            else "passed",
            repeated=len(residues) < len(runs),
        )
        summary["verdict"] = assurance["verdict"]
        summary["assurance"] = assurance
    elif bound is not None:
        summary["assurance"] = _assurance(
            bound,
            confidence,
            stats["planned"],
            stats["evaluated"],
            stats["failed"],
            stats["distinct"],
            worst,
            repeated=len(residues) < len(runs),
        )
    return summary


def _mcnemar(b: int, c: int) -> float:
    """Exact two-sided McNemar p-value: a binomial test on the discordant pairs."""
    n = b + c
    tail = sum(comb(n, i) for i in range(min(b, c) + 1))
    return float(min(Fraction(1), Fraction(2 * tail, 2**n)))


def _paired(
    before: Sequence[Run],
    after: Sequence[Run],
    method: str | None,
    attrition: bool = False,
) -> dict[str, object]:
    """Pair each evaluable treatment with the one of the same seed and trial.
    With ``attrition`` an improvement is ``insufficient``, as in the unpaired
    comparison."""

    def keyed(runs: Sequence[Run]) -> dict[tuple[int, int, int], bool]:
        seen: dict[int, int] = {}
        table = {}
        for run in runs:
            seed = run.design.seed
            # The k-th run with a seed pairs with the k-th run with it on the other side.
            k = seen[seed] = seen.get(seed, -1) + 1
            for row in run.results:
                if _evaluable(row, run):
                    table[(seed, k, row.trial)] = row.outcome == "Failed"
        return table

    return _paired_tables(keyed(before), keyed(after), method, attrition)


_PairKey = TypeVar("_PairKey")


def _paired_tables(
    b: dict[_PairKey, bool],
    a: dict[_PairKey, bool],
    method: str | None,
    attrition: bool = False,
) -> dict[str, object]:
    """Apply the paired arithmetic to already keyed treatment outcomes."""
    common = [k for k in b if k in a]
    both = sum(b[k] and a[k] for k in common)
    before_only = sum(b[k] and not a[k] for k in common)
    after_only = sum(a[k] and not b[k] for k in common)
    n = len(common)
    result: dict[str, object] = {
        "pairs": n,
        "both": both,
        "before_only": before_only,
        "after_only": after_only,
        "neither": n - both - before_only - after_only,
        "difference": None,
        "newcombe95": None,
        "mcnemar_p": None,
        "verdict": "insufficient",
    }
    if not n or method is None:
        return result
    diff = (after_only - before_only) / n
    result["difference"] = diff
    if method == "exact":
        result["verdict"] = (
            "regressed"
            if diff > 0
            else "insufficient"
            if diff < 0 and attrition
            else "improved"
            if diff < 0
            else "unchanged"
        )
        return result
    # Newcombe (1998), paired data, method 10: the two Wilson intervals combined
    # with a continuity-corrected phi correlation.
    e, f, g, h = both, after_only, before_only, n - both - before_only - after_only
    p1, p2 = (e + f) / n, (e + g) / n
    l1, u1 = _wilson(e + f, n)
    l2, u2 = _wilson(e + g, n)
    numerator = float(e * h - f * g)
    if numerator > 0:
        numerator = max(numerator - n / 2, 0.0)
    denominator = (e + f) * (g + h) * (e + g) * (f + h)
    phi = numerator / sqrt(denominator) if denominator else 0.0
    dl1, du1, dl2, du2 = p1 - l1, u1 - p1, p2 - l2, u2 - p2
    low = diff - sqrt(max(0.0, dl1 * dl1 - 2 * phi * dl1 * du2 + du2 * du2))
    high = diff + sqrt(max(0.0, du1 * du1 - 2 * phi * du1 * dl2 + dl2 * dl2))
    result["newcombe95"] = [low, high]
    result["mcnemar_p"] = _mcnemar(after_only, before_only)
    result["verdict"] = (
        "regressed"
        if low > 0
        else "insufficient"
        if high < 0 and attrition
        else "improved"
        if high < 0
        else "no_detectable_change"
    )
    return result


def comparison(
    before: Run | Sequence[Run], after: Run | Sequence[Run]
) -> dict[str, object]:
    """Treatment failure-rate change with a Newcombe hybrid score interval.

    Two runs must come from the same executable design. A side may also be a pool
    of runs (see :func:`pool`); pools on both sides must share the design apart
    from the seed. The interval assumes independent trials. ``paired`` pairs each
    evaluable treatment with the one of the same seed and trial on the other side
    and adds Newcombe's paired interval and an exact McNemar test. ``warnings``
    flags evidence that the rates alone hide: a run that stopped early, planned
    treatments that were never evaluated, or a pool that repeats a seed. A safety
    failure in ``after`` still fails the gate.
    """
    if isinstance(before, Run) and isinstance(after, Run):
        if before.design != after.design:
            raise ValueError(
                "Compare records made with the same executable experiment definition"
            )
        left: tuple[Run, ...] = (before,)
        right: tuple[Run, ...] = (after,)
    else:
        left = _pooled((before,) if isinstance(before, Run) else before)
        right = _pooled((after,) if isinstance(after, Run) else after)
        if replace(left[0].design, seed=0) != replace(right[0].design, seed=0):
            raise ValueError(
                "Compare records made with the same executable experiment definition"
            )
    b, a = _statistics(left), _statistics(right)
    sampling = left[0].design.sampling
    # A lower rate among fewer treatments than planned is no improvement when the
    # definition declares how its trials sample (ADR 0027).
    attrition = sampling is not None and any(
        s["evaluated"] < s["planned"] for s in (b, a)
    )
    method: Literal["exact", "newcombe"] | None = None
    result: dict[str, object] = {
        "before": b,
        "after": a,
        "difference": None,
        "newcombe95": None,
        "verdict": "insufficient",
        "method": None,
        "warnings": _cautions([left, right], [b, a]),
    }
    n0, k0 = b["evaluated"], b["failed"]
    n1, k1 = a["evaluated"], a["failed"]
    if n0 and n1:
        p0, p1 = k0 / n0, k1 / n1
        diff = p1 - p0
        result["difference"] = diff
        if (
            b["distinct"] <= 1 and a["distinct"] <= 1
            if sampling is None
            else sampling == "scripted"
        ):
            method = "exact"
            result["verdict"] = (
                "regressed" if diff > 0 else "improved" if diff < 0 else "unchanged"
            )
        else:
            l0, u0 = _wilson(k0, n0)
            l1, u1 = _wilson(k1, n1)
            # Squares are products: IEEE 754 rounds a product correctly on every
            # platform, while the C library's pow need not, so the interval keeps
            # the same bits everywhere.
            dl1, du0, du1, dl0 = p1 - l1, u0 - p0, u1 - p1, p0 - l0
            low = diff - sqrt(dl1 * dl1 + du0 * du0)
            high = diff + sqrt(du1 * du1 + dl0 * dl0)
            method = "newcombe"
            result["newcombe95"] = [low, high]
            result["verdict"] = (
                "regressed"
                if low > 0
                else "improved"
                if high < 0
                else "no_detectable_change"
            )
    result["method"] = method
    if attrition and result["verdict"] == "improved":
        result["verdict"] = "insufficient"
    result["paired"] = _paired(left, right, method, attrition)
    if left[0].registered is not None and right[0].registered is not None:
        result["registered"] = _registered_change(
            left[0].registered, right[0].registered
        )
    return result


class SearchSide(TypedDict):
    """One exploration of a :class:`SearchComparison`, in brief."""

    variant: str
    depth: int
    budget: int
    work: NotRequired[int]
    control: Verdict
    complete: bool
    halt: NotRequired[SearchHalt]
    verdict: Verdict
    candidates: int
    findings: int


class SearchChange(TypedDict):
    """A fault set that violated a check in one exploration, and how the other
    one judged it: ``violation``, ``passed``, ``incomplete``, ``ineffective``
    or ``not run``. ``finding`` numbers it among the findings
    (``finding-N.json``) of the later exploration for a new, persisting,
    masked or unsearched finding, else of the earlier one; ``issues`` are that
    candidate's."""

    finding: int
    faults: list[dict[str, object]]
    issues: list[str]
    before: str
    after: str


class MaskedChange(SearchChange):
    """A later finding the earlier search skipped because it contains the
    earlier findings numbered ``by``."""

    by: list[int]


class MovedSource(TypedDict):
    """The earlier finding whose aligned fault moved to another invocation."""

    finding: int
    faults: list[dict[str, object]]


class MovedChange(TypedDict):
    """A later finding aligned with an earlier finding at a moved invocation."""

    finding: int
    faults: list[dict[str, object]]
    issues: list[str]
    before: Literal["violation"]
    after: Literal["violation"]
    earlier: MovedSource


class LostCall(TypedDict):
    """A call the earlier search placed faults on after ``faults`` (none for
    the control) that the later search made in only ``trials`` of its arms
    there: the k-th ``invocation`` of ``operation`` by ``agent``."""

    faults: list[dict[str, object]]
    operation: str
    agent: str
    invocation: int
    trials: int


class ManifestChange(TypedDict):
    """A host's manifest entry that differs between two searches; None where
    one side has no such entry. The perturb.* entries describe the SDK, not
    the system, and are never compared."""

    entry: str
    before: str | None
    after: str | None


class SearchComparison(TypedDict):
    """What changed between two searches of one definition (ADR 0039), with
    what their hosts registered and recorded differently (ADR 0052), which
    never decides the verdict."""

    name: str
    target: str
    before: SearchSide
    after: SearchSide
    verdict: Verdict
    new: list[SearchChange]
    persisting: list[SearchChange]
    moved: list[MovedChange]
    masked: list[MaskedChange]
    unsearched: list[SearchChange]
    fixed: list[SearchChange]
    unresolved: list[SearchChange]
    lost: list[LostCall]
    reasons: list[str]
    registered: RegisteredChange
    manifest: list[ManifestChange]


def _side(e: Exploration) -> SearchSide:
    side: SearchSide = {
        "variant": e.variant,
        "depth": e.depth,
        "budget": e.budget,
        "control": e.control,
        "complete": e.complete,
        "verdict": e.verdict,
        "candidates": len(e.candidates),
        "findings": sum(c.verdict == "violation" for c in e.candidates),
    }
    if e.work is not None:
        side["work"] = e.work
    if e.halt is not None:
        side["halt"] = e.halt
    return side


def _fault_set(faults: Sequence[Fault]) -> frozenset[tuple[object, ...]]:
    return frozenset(
        (
            f.operation,
            f.kind,
            f.agent,
            f.invocation,
            f.ms,
            f.value,
            f.start,
            f.limit,
            f.domain,
            f.until,
            f.calls,
        )
        for f in faults
    )


def _baseline_calls(e: Exploration) -> tuple[tuple[str, str, int], ...]:
    """The first control's calls, with invocation numbers per operation/agent."""
    if e.boundary is None or not e.boundary.baseline:
        return ()
    counts: dict[tuple[str, str], int] = {}
    calls: list[tuple[str, str, int]] = []
    for event in e.boundary.baseline[0].events:
        if event.kind != "call":
            continue
        key = (event.name, event.agent)
        counts[key] = counts.get(key, 0) + 1
        calls.append((*key, counts[key]))
    return tuple(calls)


def _call_lcs_length(
    left: Sequence[tuple[str, str]], right: Sequence[tuple[str, str]]
) -> int:
    """The length of an LCS of two control call streams."""
    lengths = [0] * (len(right) + 1)
    for a in left:
        previous = 0
        for j, b in enumerate(right, 1):
            old = lengths[j]
            lengths[j] = previous + 1 if a == b else max(lengths[j], lengths[j - 1])
            previous = old
    return lengths[-1]


class _CallAlignment:
    """Cached LCS evidence for two bounded control call streams."""

    def __init__(
        self,
        left: Sequence[tuple[str, str, int]],
        right: Sequence[tuple[str, str, int]],
    ) -> None:
        self.left = tuple((op, agent) for op, agent, _ in left)
        self.right = tuple((op, agent) for op, agent, _ in right)
        self.length = _call_lcs_length(self.left, self.right)
        self.left_positions = {site: i for i, site in enumerate(left)}
        self.right_positions = {site: i for i, site in enumerate(right)}
        self._gaps: dict[tuple[int, int, int, int], int] = {}

    def _gap(self, i: int, end_i: int, j: int, end_j: int) -> int:
        key = (i, end_i, j, end_j)
        if key not in self._gaps:
            self._gaps[key] = _call_lcs_length(self.left[i:end_i], self.right[j:end_j])
        return self._gaps[key]

    def supports(self, anchors: Sequence[tuple[int, int]]) -> bool:
        """Whether one maximum LCS contains every paired call position."""
        if not anchors or not self.length:
            return False
        previous_i = previous_j = -1
        covered = 0
        for i, j in anchors:
            if i <= previous_i or j <= previous_j or self.left[i] != self.right[j]:
                return False
            covered += self._gap(previous_i + 1, i, previous_j + 1, j) + 1
            previous_i, previous_j = i, j
        covered += self._gap(
            previous_i + 1,
            len(self.left),
            previous_j + 1,
            len(self.right),
        )
        return covered == self.length


def _move_identity(fault: Fault) -> tuple[object, ...]:
    """What a moved fault must keep: all but its invocation (ADR 0059)."""
    return (
        fault.operation,
        fault.kind,
        fault.agent or "",
        fault.ms or 0,
        fault.value or "",
        fault.calls or 0,
    )


def _moved_alignment(
    earlier: Candidate,
    later: Candidate,
    alignment: _CallAlignment,
) -> bool:
    """Whether equal fault sets differing only by invocation share a control LCS."""
    if len(earlier.faults) != len(later.faults):
        return False
    if any(fault.invocation is None for fault in (*earlier.faults, *later.faults)):
        return False

    earlier_faults = sorted(
        earlier.faults, key=lambda f: (*_move_identity(f), f.invocation or 0)
    )
    later_faults = sorted(
        later.faults, key=lambda f: (*_move_identity(f), f.invocation or 0)
    )
    aligned = list(zip(earlier_faults, later_faults, strict=True))
    if any(_move_identity(a) != _move_identity(b) for a, b in aligned):
        return False
    if not any(a.invocation != b.invocation for a, b in aligned):
        return False

    anchors = set[tuple[int, int]]()
    for a, b in aligned:
        if (
            a.agent is None
            or b.agent is None
            or a.invocation is None
            or b.invocation is None
        ):
            return False
        i = alignment.left_positions.get((a.operation, a.agent, a.invocation))
        j = alignment.right_positions.get((b.operation, b.agent, b.invocation))
        if i is None or j is None:
            return False
        anchors.add((i, j))
    return alignment.supports(sorted(anchors))


def _broken(c: Candidate) -> frozenset[str]:
    """The checks a finding broke: its ``check-N`` and ``unhandled`` issues."""
    return frozenset(i for i in c.issues if i.startswith("check-") or i == "unhandled")


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def compare_searches(before: Exploration, after: Exploration) -> SearchComparison:
    """The findings of ``after`` against those of ``before``, two explorations
    of the same executable definition, matched first by exact fault sets
    (ADR 0039, #53), then by a supported move in their control call streams.

    A finding of ``after`` whose fault set violated a check in ``before`` is
    ``persisting`` when it breaks no check the earlier finding did not, and
    ``new`` otherwise. One whose set ``before`` did not run is ``masked`` when
    the set contains earlier findings (``by``): the earlier search skipped it
    as their superset. A failure that lasts from a call contains the fail at
    the call ``before`` listed at that ordinal after the same faults (#76). It
    is ``unsearched`` when ``before`` could not cover it:
    the set has more faults than its depth or a kind it did not register, a
    budget or a stop ended it, or one of its incomplete candidates is the set
    or a part of it. A finding whose fault set differs only by invocation can
    be ``moved`` when it breaks no new check and one LCS of the first control
    trials' calls contains all corresponding call positions. Exact identities
    take precedence, and each earlier finding claims at most one later finding.
    Any other finding of ``after`` is ``new``. A finding of ``before`` is
    ``fixed`` when ``after`` ran its fault set and passed, and ``unresolved``
    when ``after`` left it incomplete or ineffective or did not run it. A
    call that ``before`` placed faults on after some fault set (or
    after none) is ``lost`` when ``after`` made it in only some of its arms
    after the same set, so it explored it no more; a call ``after`` no longer
    makes at all is not lost.

    The verdict is ``violation`` for a new finding or a later control that
    failed, ``incomplete`` when ``reasons`` say why the comparison cannot vouch
    for what it did not find (the later control did not pass, the later search
    ran no candidate, every one of them changed nothing, the budget or a stop
    ended it or a candidate did not finish; a masked finding broke a check its
    earlier findings did not; a finding was unsearched; a call was lost), and
    ``passed`` otherwise. A placement that changed nothing is no reason by
    itself. A persisting, moved or masked finding is known, so it does not fail
    the comparison; ``after``'s own verdict still does.
    """

    def design(e: Exploration) -> dict[str, object]:
        return _ordered(replace(e.design, hypothesis="redacted").definition())

    if design(before) != design(after):
        raise ValueError(
            "Compare searches of the same executable experiment definition"
        )

    def firsts(e: Exploration) -> dict[frozenset[tuple[object, ...]], Candidate]:
        seen: dict[frozenset[tuple[object, ...]], Candidate] = {}
        for c in e.candidates:
            seen.setdefault(_fault_set(c.faults), c)
        return seen

    def change(n: int, c: Candidate, earlier: str, later: str) -> SearchChange:
        return {
            "finding": n,
            "faults": [_exact(f) for f in c.faults],
            "issues": list(c.issues),
            "before": earlier,
            "after": later,
        }

    known, now = firsts(before), firsts(after)
    found = [
        (n, _fault_set(c.faults), c)
        for n, c in enumerate(
            (c for c in before.candidates if c.verdict == "violation"), 1
        )
    ]
    stalled_before = [
        _fault_set(c.faults) for c in before.candidates if c.verdict == "incomplete"
    ]
    registered = set(before.registered.kinds if before.registered else ())
    unregistered = set(after.registered.kinds if after.registered else ()) - registered

    numbers: dict[frozenset[tuple[object, ...]], int] = {}
    for n, c in enumerate(before.candidates, 1):
        numbers.setdefault(_fault_set(c.faults), n)
    listed = before.boundary.calls if before.boundary else ()

    def covered(c: Candidate) -> frozenset[tuple[object, ...]]:
        """The set with the fail each failure that lasts in it contains,
        where the earlier search listed the call it starts from."""
        held = set(_fault_set(c.faults))
        for i, f in enumerate(c.faults):
            if f.kind == "outage" or f.invocation is not None:
                continue
            after = numbers.get(_fault_set(c.faults[:i])) if i else 0
            held |= _fault_set(
                tuple(
                    Fault(f.operation, f.kind, agent=f.agent, invocation=s.invocation)
                    for s in listed
                    if (s.after, s.operation, s.agent, s.ordinal)
                    == (after, f.operation, f.agent, f.start)
                )
            )
        return frozenset(held)

    def uncovered(key: frozenset[tuple[object, ...]], c: Candidate) -> bool:
        return (
            len(c.faults) > before.depth
            or not before.complete
            or any(f.kind in unregistered for f in c.faults)
            or any(part <= key for part in stalled_before)
        )

    new: list[SearchChange] = []
    persisting: list[SearchChange] = []
    moved: list[MovedChange] = []
    masked: list[MaskedChange] = []
    unsearched: list[SearchChange] = []
    fixed: list[SearchChange] = []
    unresolved: list[SearchChange] = []
    hidden = 0
    later = list(
        enumerate((c for c in after.candidates if c.verdict == "violation"), 1)
    )
    source_numbers: dict[frozenset[tuple[object, ...]], int] = {}
    for n, key, _ in found:
        source_numbers.setdefault(key, n)
    exact_finding_keys = set(source_numbers)
    exact_sources: set[int] = set()
    for _, c in later:
        first = known.get(_fault_set(c.faults))
        if first is not None and first.verdict == "violation":
            exact_source_number = source_numbers.get(_fault_set(first.faults))
            if exact_source_number is not None:
                exact_sources.add(exact_source_number)

    left_calls, right_calls = _baseline_calls(before), _baseline_calls(after)
    alignment: _CallAlignment | None = None
    claimed_sources = set(exact_sources)
    claimed_later: set[int] = set()
    moved_sources: dict[int, tuple[int, Candidate]] = {}

    def fault_pattern(candidate: Candidate) -> tuple[tuple[object, ...], ...]:
        return tuple(sorted(_move_identity(fault) for fault in candidate.faults))

    later_by_pattern: dict[
        tuple[tuple[object, ...], ...], list[tuple[int, Candidate]]
    ] = {}
    for later_n, candidate in later:
        later_by_pattern.setdefault(fault_pattern(candidate), []).append(
            (later_n, candidate)
        )
    for candidates in later_by_pattern.values():
        candidates.sort(
            key=lambda pair: (
                # Preserve the canonical candidate-fault order for tie-breaking.
                tuple(fault.invocation or 0 for fault in pair[1].faults),
                pair[0],
            )
        )

    for source_n, key, source in found:
        if source_n in exact_sources or known.get(key) is not source:
            continue
        if not left_calls or not right_calls:
            break
        for later_n, candidate in later_by_pattern.get(fault_pattern(source), ()):
            later_key = _fault_set(candidate.faults)
            if (
                later_n in claimed_later
                or later_key in exact_finding_keys
                or not _broken(candidate) <= _broken(source)
            ):
                continue
            if alignment is None:
                alignment = _CallAlignment(left_calls, right_calls)
            if not _moved_alignment(source, candidate, alignment):
                continue
            moved_sources[later_n] = (source_n, source)
            claimed_sources.add(source_n)
            claimed_later.add(later_n)
            break

    for n, c in later:
        key = _fault_set(c.faults)
        first = known.get(key)
        status = "not run" if first is None else first.verdict
        if first is not None and status == "violation":
            (persisting if _broken(c) <= _broken(first) else new).append(
                change(n, c, status, "violation")
            )
            continue
        if n in moved_sources:
            earlier_n, earlier_candidate = moved_sources[n]
            moved.append(
                {
                    "finding": n,
                    "faults": [_exact(f) for f in c.faults],
                    "issues": list(c.issues),
                    "before": "violation",
                    "after": "violation",
                    "earlier": {
                        "finding": earlier_n,
                        "faults": [_exact(f) for f in earlier_candidate.faults],
                    },
                }
            )
            continue
        held = covered(c)
        by = [m for m, part, _ in found if part <= held] if first is None else []
        if by:
            broken = frozenset[str]().union(
                *(_broken(f) for m, _, f in found if m in by)
            )
            hidden += not _broken(c) <= broken
            masked.append({**change(n, c, status, "violation"), "by": by})
        elif status in ("not run", "incomplete") and uncovered(key, c):
            unsearched.append(change(n, c, status, "violation"))
        else:
            new.append(change(n, c, status, "violation"))
    for n, key, c in found:
        if n in claimed_sources:
            continue
        later_first = now.get(key)
        status = "not run" if later_first is None else later_first.verdict
        if status == "passed":
            fixed.append(change(n, c, "violation", status))
        elif status != "violation":
            unresolved.append(change(n, c, "violation", status))

    def prefixes(e: Exploration) -> list[frozenset[tuple[object, ...]]]:
        return [frozenset(), *(_fault_set(c.faults) for c in e.candidates)]

    earlier_prefix, later_prefix = prefixes(before), prefixes(after)
    varied = {
        (later_prefix[v.after], v.operation, v.agent, v.invocation): v.trials
        for v in after.varied
    }
    lost: list[LostCall] = []
    for s in before.boundary.calls if before.boundary else ():
        site = (earlier_prefix[s.after], s.operation, s.agent, s.invocation)
        if site in varied:
            prefix = before.candidates[s.after - 1].faults if s.after else ()
            lost.append(
                {
                    "faults": [_exact(f) for f in prefix],
                    "operation": s.operation,
                    "agent": s.agent,
                    "invocation": s.invocation,
                    "trials": varied[site],
                }
            )
    reasons: list[str] = []
    if after.control != "passed":
        reasons.append(
            f"the later control is {after.control}: the control must pass to explore"
        )
    else:
        if not after.candidates:
            reasons.append("the later search ran no candidate")
        elif all(c.verdict == "ineffective" for c in after.candidates):
            reasons.append("every later candidate changed nothing")
        if not after.complete:
            if after.halt == "work":
                reasons.append("the proposal budget ended the later search")
            else:
                reasons.append("the budget or a stop ended the later search")
        stalled = sum(c.verdict == "incomplete" for c in after.candidates)
        if stalled:
            reasons.append(
                f"{stalled} later candidate{'s' * (stalled != 1)} did not finish "
                "with evidence"
            )
    if hidden:
        reasons.append(
            _plural(hidden, "later finding breaks", "later findings break")
            + " another check than the findings that hid "
            + ("it" if hidden == 1 else "them")
        )
    if unsearched:
        reasons.append(
            "the earlier search could not cover "
            + _plural(len(unsearched), "later finding", "later findings")
            + ": explore the baseline again with the same depth, budget and kinds"
        )
    if lost:
        reasons.append(
            _plural(len(lost), "call", "calls")
            + " that the earlier search covered now "
            + ("varies" if len(lost) == 1 else "vary")
        )
    verdict: Verdict = (
        "violation"
        if new or after.control == "violation"
        else "incomplete"
        if reasons
        else "passed"
    )
    moved.sort(key=lambda item: item["earlier"]["finding"])
    return {
        "name": after.design.name,
        "target": after.design.target,
        "before": _side(before),
        "after": _side(after),
        "verdict": verdict,
        "new": new,
        "persisting": persisting,
        "moved": moved,
        "masked": masked,
        "unsearched": unsearched,
        "fixed": fixed,
        "unresolved": unresolved,
        "lost": lost,
        "reasons": reasons,
        "registered": _registered_change(
            _stated(before.registered), _stated(after.registered)
        ),
        "manifest": [
            {
                "entry": k,
                "before": before.manifest.get(k),
                "after": after.manifest.get(k),
            }
            for k in sorted(before.manifest.keys() | after.manifest.keys())
            if not k.startswith("perturb.")
            and before.manifest.get(k) != after.manifest.get(k)
        ],
    }


def _stated(registered: Registered | None) -> Registered:
    return registered if registered is not None else Registered({}, {})


def _named(f: dict[str, object]) -> str:
    """A candidate's fault as the command lines print it: an outage of a
    domain or a failure that lasts from a call (#76), or an effect at one."""
    limit = f", at most {f['limit']} calls" if f.get("limit", 256) != 256 else ""
    if f["kind"] == "outage":
        return (
            f"outage of {f['domain']} from call {f['start']}"
            + (f" for {f['ms']} ms" if "ms" in f else "")
            + (f" until {f['until']}" if "until" in f else "")
            + limit
        )
    if "invocation" not in f:
        return (
            f"{f['kind']} on {f['operation']} from call {f['start']} "
            f"by {f['agent']}{limit}"
        )
    return (
        f"{f['kind']}"
        + (f" {f['ms']} ms" if "ms" in f else f" {f['value']}" if "value" in f else "")
        + (f" after {f['calls']} calls" if "calls" in f else "")
        + f" on {f['operation']} #{f['invocation']} by {f['agent']}"
    )


def _trigger(faults: Sequence[dict[str, object]]) -> str:
    """Exact faults as the command lines print them."""
    return " then ".join(_named(f) for f in faults)


def _lost(call: LostCall) -> str:
    """A lost call as the command lines name it."""
    after = f" after {_trigger(call['faults'])}" if call["faults"] else ""
    return f"{call['operation']} #{call['invocation']} by {call['agent']}{after}"


def _search_entries(change: SearchComparison) -> list[tuple[str, str]]:
    """Each finding and lost call of a search comparison: its class and the
    line the command lines print for it, in their order."""
    entries = [
        (
            "new",
            f"new finding-{c['finding']}: {_trigger(c['faults'])} "
            f"(before: {c['before']}): {' '.join(c['issues'])}",
        )
        for c in change["new"]
    ]
    entries += [
        (
            "persisting",
            f"persisting finding-{c['finding']}: {_trigger(c['faults'])}: "
            f"{' '.join(c['issues'])}",
        )
        for c in change["persisting"]
    ]
    entries += [
        (
            "moved",
            f"moved finding-{move['finding']}: {_trigger(move['faults'])} "
            f"(from finding-{move['earlier']['finding']}: "
            f"{_trigger(move['earlier']['faults'])}): {' '.join(move['issues'])}",
        )
        for move in change["moved"]
    ]
    entries += [
        (
            "masked",
            f"masked finding-{m['finding']}: {_trigger(m['faults'])} "
            f"(by {', '.join(f'finding-{n}' for n in m['by'])} before): "
            f"{' '.join(m['issues'])}",
        )
        for m in change["masked"]
    ]
    entries += [
        (
            "unsearched",
            f"unsearched finding-{c['finding']}: {_trigger(c['faults'])} "
            f"(before: {c['before']}): {' '.join(c['issues'])}",
        )
        for c in change["unsearched"]
    ]
    entries += [
        ("fixed", f"fixed: {_trigger(c['faults'])} (finding-{c['finding']} before)")
        for c in change["fixed"]
    ]
    entries += [
        ("unresolved", f"unresolved: {_trigger(c['faults'])} (after: {c['after']})")
        for c in change["unresolved"]
    ]
    entries += [
        (
            "lost",
            f"lost: {_lost(call)} (made in only "
            f"{_plural(call['trials'], 'later trial', 'later trials')})",
        )
        for call in change["lost"]
    ]
    return entries


def search_lines(change: SearchComparison) -> list[str]:
    """A search comparison in a few lines, as the command lines print it."""
    lines = [
        f"{change['name']} {change['before']['variant']} to "
        f"{change['after']['variant']}: {change['verdict']}; "
        f"{len(change['new'])} new, {len(change['persisting'])} persisting, "
        f"{len(change['moved'])} moved, {len(change['masked'])} masked, "
        f"{len(change['unsearched'])} unsearched, "
        f"{len(change['fixed'])} fixed, {len(change['unresolved'])} unresolved, "
        f"{len(change['lost'])} lost"
    ]
    lines += [f"  {text}" for _, text in _search_entries(change)]
    lines += [f"  {reason}" for reason in change["reasons"]]
    lines += _registered_lines(change["registered"])
    lines += [
        f"  manifest {m['entry']}: {m['before'] or '(none)'} to {m['after'] or '(none)'}"
        for m in change["manifest"]
    ]
    return lines


def _search_junit(change: SearchComparison) -> str:
    """One testcase for the later search, one per finding and one per lost
    call: a new finding fails, a persisting, masked or unresolved one is
    skipped, an unsearched finding and a lost call are errors, and a fixed
    finding passes."""
    cases: list[tuple[str, tuple[str, str, str] | None]] = []
    reasons = "; ".join(change["reasons"])
    if change["after"]["control"] == "violation":
        cases.append(("search", ("failure", "violation", reasons)))
    elif reasons:
        cases.append(("search", ("error", "incomplete", reasons)))
    else:
        cases.append(("search", None))
    for c in change["new"]:
        text = f"before: {c['before']}; {' '.join(c['issues'])}"
        cases.append((_trigger(c["faults"]), ("failure", "new", text)))
    for c in change["persisting"]:
        cases.append(
            (_trigger(c["faults"]), ("skipped", "persisting", " ".join(c["issues"])))
        )
    for move in change["moved"]:
        earlier = move["earlier"]
        text = (
            f"from finding-{earlier['finding']}: "
            f"{_trigger(earlier['faults'])}; {' '.join(move['issues'])}"
        )
        cases.append((_trigger(move["faults"]), ("skipped", "moved", text)))
    for m in change["masked"]:
        by = ", ".join(f"finding-{n}" for n in m["by"])
        text = f"by {by}; {' '.join(m['issues'])}"
        cases.append((_trigger(m["faults"]), ("skipped", "masked", text)))
    for c in change["unsearched"]:
        text = f"before: {c['before']}; {' '.join(c['issues'])}"
        cases.append((_trigger(c["faults"]), ("error", "unsearched", text)))
    for c in change["fixed"]:
        cases.append((_trigger(c["faults"]), None))
    for c in change["unresolved"]:
        cases.append(
            (_trigger(c["faults"]), ("skipped", "unresolved", f"after: {c['after']}"))
        )
    for call in change["lost"]:
        text = f"made in only {_plural(call['trials'], 'later trial', 'later trials')}"
        cases.append((_lost(call), ("error", "lost", text)))
    return _junit(change["name"], change["target"], cases)


def _exploration_reasons(e: Exploration) -> list[str]:
    """Why one search cannot vouch for what it did not find: the reasons
    :func:`compare_searches` states for a later search, and the size of
    explore.json where the command lines name it."""
    if e.control != "passed":
        return [f"the control is {e.control}: the control must pass to explore"]
    reasons = []
    if not e.candidates:
        reasons.append("the search ran no candidate")
    elif all(c.verdict == "ineffective" for c in e.candidates):
        reasons.append("every candidate changed nothing")
    if not e.complete:
        sized = e.boundary is not None and e.boundary.size > 0
        reasons.append(
            "the proposal budget ended the search"
            if e.halt == "work"
            else "a stop interrupted the proposal count"
            if e.stopped_at is not None
            else "the size of explore.json ended the search"
            if sized
            else "the budget or a stop ended the search"
        )
    stalled = sum(c.verdict == "incomplete" for c in e.candidates)
    if stalled:
        reasons.append(
            f"{stalled} candidate{'s' * (stalled != 1)} did not finish with evidence"
        )
    return reasons


def _exploration_junit(e: Exploration) -> str:
    """One testcase for the search and one failing testcase per finding
    (#72). The search fails when the control violated a check and is an error
    when it cannot vouch for what it did not find, so the report fails exactly
    when the command lines exit 1 and holds an error whenever they exit 3."""
    reasons = _exploration_reasons(e)
    text = "; ".join(reasons)
    cases: list[tuple[str, tuple[str, str, str] | None]] = [
        (
            "search",
            ("failure", "violation", text)
            if e.control == "violation"
            else ("error", "incomplete", text)
            if reasons
            else None,
        )
    ]
    findings = (c for c in e.candidates if c.verdict == "violation")
    for n, c in enumerate(findings, 1):
        cases.append(
            (
                _trigger([_exact(f) for f in c.faults]),
                ("failure", f"finding-{n}.json", " ".join(c.issues)),
            )
        )
    return _junit(e.design.name, e.design.target, cases)


def _junit(
    name: str, target: str, cases: list[tuple[str, tuple[str, str, str] | None]]
) -> str:
    """A JUnit suite of named testcases, each passed or with its tag, message
    and text."""
    tags = [outcome[0] for _, outcome in cases if outcome is not None]
    suite = ET.Element(
        "testsuite",
        {
            "name": name,
            "tests": str(len(cases)),
            "failures": str(tags.count("failure")),
            "errors": str(tags.count("error")),
            "skipped": str(tags.count("skipped")),
        },
    )
    for case_name, outcome in cases:
        case = ET.SubElement(suite, "testcase", classname=target, name=case_name)
        if outcome is not None:
            tag, message, text = outcome
            ET.SubElement(case, tag, message=message).text = text
    return "<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(
        suite, encoding="unicode"
    )


_SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"

# The rules of every SARIF file Perturb writes, in this order, as id, default
# level, short and full description (ADR 0082). The three runtimes hold the
# same table, so the files are byte for byte the same.
_SARIF_RULES: tuple[tuple[str, str, str, str], ...] = (
    (
        "violation",
        "error",
        "A check was violated",
        "An arm of the run, or the control of the search, violated a check of "
        "the definition: the agent broke an obligation under the faults the "
        "definition injects.",
    ),
    (
        "finding",
        "error",
        "A set of faults makes the agent violate a check",
        "The search found a set of faults under which the agent violates a "
        "check while the control passes. finding-N.json beside this file is a "
        "definition that reproduces it with perturb run.",
    ),
    (
        "new",
        "error",
        "A finding the earlier search did not have",
        "compare-search found a finding whose fault set the earlier search ran "
        "without breaking the same checks: the change introduced it.",
    ),
    (
        "incomplete",
        "warning",
        "The evidence cannot decide",
        "An arm or a search ended without the evidence to pass or fail: a check "
        "left open, a fault that never fired or never applied, a stop, a "
        "deadline, an error in the host, or a search that cannot vouch for "
        "what it did not find.",
    ),
    (
        "unsearched",
        "warning",
        "A finding the earlier search could not cover",
        "compare-search found a finding whose fault set the earlier search "
        "could not cover: it has more faults than its depth or a kind it did "
        "not register, or the budget, a stop or an incomplete candidate ended "
        "it there.",
    ),
    (
        "lost",
        "warning",
        "A call the later search explored no more",
        "compare-search found a call the earlier search placed faults on that "
        "the later search made in only some of its arms after the same faults, "
        "so it explored it no more.",
    ),
    (
        "unresolved",
        "warning",
        "An earlier finding the later search did not confirm fixed",
        "compare-search found an earlier finding whose fault set the later "
        "search left incomplete, changed nothing with or did not run: the fix "
        "is not confirmed.",
    ),
    (
        "persisting",
        "note",
        "A finding the earlier search had too",
        "compare-search found a finding whose fault set broke the same checks "
        "in the earlier search: it is known and does not fail the comparison.",
    ),
    (
        "masked",
        "note",
        "A finding the earlier search skipped as a superset of its findings",
        "compare-search found a finding whose fault set the earlier search "
        "skipped because it contains earlier findings: it is known and does not "
        "fail the comparison.",
    ),
    (
        "assurance",
        "warning",
        "The treatments cannot bound the failure rate",
        "A run that declares independent sampling states whether its "
        "treatments rule out the failure rate the definition tolerates. A "
        "warning means too few treatments or no tolerance; a note means the "
        "arms already show the failure or the missing treatments.",
    ),
    (
        "moved",
        "note",
        "A finding shifted from an earlier invocation",
        "compare-search matched a finding to an earlier finding at shifted "
        "invocations: it is known and does not fail the comparison.",
    ),
)
_SARIF_INDEX = {rule[0]: n for n, rule in enumerate(_SARIF_RULES)}
_SARIF_HELP = "https://github.com/yoichiozaki/perturb/blob/main/docs/guide/ci.md#sarif"


def _artifact_uri(path: str | os.PathLike[str]) -> str:
    """The SARIF artifact URI of a path as a command line was given it (ADR
    0082): its segments split at ``/`` and ``\\``, without empty and ``.``
    segments, joined by ``/`` after a ``/`` when the path began with a
    separator, with every UTF-8 byte outside ``A-Z a-z 0-9 - . _ ~ /``
    percent-encoded. A path relative to the repository's root is what code
    scanning matches against its files."""
    text = os.fspath(path)
    segments = [s for s in re.split(r"[/\\]", text) if s not in ("", ".")]
    joined = ("/" if text[:1] in ("/", "\\") else "") + "/".join(segments)
    return quote(joined, safe="/", errors="surrogateescape")


def _sarif(
    entries: Sequence[tuple[str, str, str]], path: str | os.PathLike[str]
) -> str:
    """A SARIF 2.1.0 log with one result per entry, as rule, level and
    message, each located at the first line of ``path``."""
    location = {
        "physicalLocation": {
            "artifactLocation": {"uri": _artifact_uri(path)},
            "region": {"startLine": 1},
        }
    }
    rules = [
        {
            "id": rule,
            "shortDescription": {"text": short},
            "fullDescription": {"text": full},
            "help": {"text": f"{full} See {_SARIF_HELP}."},
            "defaultConfiguration": {"level": level},
        }
        for rule, level, short, full in _SARIF_RULES
    ]
    results = [
        {
            "ruleId": rule,
            "ruleIndex": _SARIF_INDEX[rule],
            "level": level,
            "message": {"text": text},
            "locations": [location],
        }
        for rule, level, text in entries
    ]
    document = {
        "$schema": _SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "Perturb",
                        "informationUri": "https://github.com/yoichiozaki/perturb",
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }
    return json.dumps(document, indent=2)


def _run_sarif(after: Run) -> list[tuple[str, str, str]]:
    """A run's SARIF results: an error for each Failed arm, a warning for each
    other arm that did not pass, and the assurance as a warning where it is a
    gate the arms cannot show and as a note where they already show it, as
    junit.xml has them."""
    entries = [
        (
            ("violation", "error")
            if row.outcome == "Failed"
            else ("incomplete", "warning")
        )
        + (f"{after.name}: {explain(row, after.design)}",)
        for row in after.results
        if row.outcome != "Passed"
    ]
    assurance = after.assurance
    if assurance is not None and assurance["verdict"] != "passed":
        gate = assurance["reason"] in ("no_tolerance", "too_few")
        entries.append(
            (
                "assurance",
                "warning" if gate else "note",
                f"{after.name}: {_assurance_text(assurance)}",
            )
        )
    return entries


def _exploration_sarif(e: Exploration) -> list[tuple[str, str, str]]:
    """An exploration's SARIF results: the search as an error when its control
    violated a check and as a warning when it cannot vouch for what it did not
    find, and an error for each finding, as junit.xml has them."""
    name = e.design.name
    reasons = _exploration_reasons(e)
    entries: list[tuple[str, str, str]] = []
    if e.control == "violation":
        entries.append(("violation", "error", f"{name}: {'; '.join(reasons)}"))
    elif reasons:
        entries.append(("incomplete", "warning", f"{name}: {'; '.join(reasons)}"))
    findings = (c for c in e.candidates if c.verdict == "violation")
    for n, c in enumerate(findings, 1):
        trigger = _trigger([_exact(f) for f in c.faults])
        entries.append(
            (
                "finding",
                "error",
                f"{name}: finding-{n}.json: {trigger}: {' '.join(c.issues)}",
            )
        )
    return entries


def _search_sarif(change: SearchComparison) -> list[tuple[str, str, str]]:
    """A search comparison's SARIF results: the later search as junit.xml has
    it, then each finding and lost call but the fixed ones at its rule's
    level, with the line the command lines print for it."""
    name = change["name"]
    reasons = "; ".join(change["reasons"])
    entries: list[tuple[str, str, str]] = []
    if change["after"]["control"] == "violation":
        entries.append(("violation", "error", f"{name}: {reasons}"))
    elif reasons:
        entries.append(("incomplete", "warning", f"{name}: {reasons}"))
    levels = {rule: level for rule, level, _, _ in _SARIF_RULES}
    entries += [
        (kind, levels[kind], f"{name}: {text}")
        for kind, text in _search_entries(change)
        if kind != "fixed"
    ]
    return entries


def _obligation(c: Check, number: int, row: Trial, design: Experiment) -> str:
    """A fact check or an attested check, and what the row's facts decided
    for it (ADR 0026, ADR 0028)."""
    if c.kind == "attested":
        rule = f"{design.profile.name if design.profile else 'profile'} {c.name}"
    elif c.kind == "count":
        rule = f"count {c.role}" + (f" per {', '.join(c.per)}" if c.per else "")
        rule += "".join(
            f" {name} {limit}"
            for name, limit in (("min", c.min), ("max", c.max))
            if limit is not None
        )
    elif c.kind == "reconciled":
        rule = f"reconciled {c.role} with {c.operation}"
    else:
        rule = f"permits {', '.join(c.consume or ())} by {', '.join(c.grant or ())}"
        rule += f", revoked by {', '.join(c.revoke)}" if c.revoke else ""
        rule += f" per {', '.join(c.scope)}" if c.scope else ""
    rule += f", closed by {c.closed}" if c.closed else ""
    order = sum(
        1 for d in design.checks[: number - 1] if d.kind in (*KINDS, "attested")
    )
    if order >= len(row.decisions):
        return rule
    decision = row.decisions[order]

    def fact(n: int) -> str:
        return f"fact {n} ({row.facts[n - 1].role})" if 0 < n <= len(row.facts) else ""

    detail = f"{rule}: {decision.reason}"
    detail += f" at {fact(decision.fact)}" if fact(decision.fact) else ""
    detail += f", after {fact(decision.reference)}" if fact(decision.reference) else ""
    return detail


def explain(row: Trial, design: Experiment) -> str:
    """One line per non-passing arm: the outcome and what each issue means."""
    parts = [f"trial {row.trial} {row.arm}: {row.outcome}"]
    for issue in row.issues:
        kind, _, suffix = issue.partition("-")
        if kind in ("check", "missing") and int(suffix) > len(design.checks):
            parts.append(f"{issue} (an unnamed 0.1.0 evaluator)")
        elif kind in ("check", "missing"):
            c = design.checks[int(suffix) - 1]
            if c.kind in ("max", "min"):
                seen = row.metrics.get(str(c.metric))
                rule = f"{c.kind} {c.metric} {c.limit}"
                detail = f"{rule}, observed {seen}" if seen is not None else rule
            elif c.kind in ("agrees", "changed"):
                observed = row.metrics.get(str(c.metric), "unknown")
                reference = row.metrics.get(str(c.reference), "unknown")
                detail = f"{c.kind} {c.metric}={observed}, reference {c.reference}={reference}"
                if (
                    c.kind == "changed"
                    and row.arm == "treatment"
                    and isinstance(observed, int)
                    and observed == reference
                ):
                    detail += ", no observed change"
            elif c.kind == "evaluator":
                detail = f"evaluator {c.name}"
            elif c.kind == "committed":
                named = row.metrics.get(str(c.metric), "unknown")
                calls = [
                    e.call
                    for e in row.events
                    if e.kind == "commit" and e.name == c.operation
                ]
                unknown = [
                    e.call
                    for e in row.events
                    if e.kind == "unknown" and e.name == c.operation
                ]
                detail = (
                    f"committed {c.operation} names call {c.metric}={named}, "
                    f"committed by {', '.join(map(str, calls)) or 'none'}"
                    + (f", unknown {', '.join(map(str, unknown))}" if unknown else "")
                )
            elif c.kind == "calls":
                made = sum(
                    e.kind == "call"
                    and e.name == c.operation
                    and (c.agent is None or e.agent == c.agent)
                    for e in row.events
                )
                by = f" by {c.agent}" if c.agent is not None else ""
                detail = f"calls {c.operation}{by} max {c.max}, observed {made}"
            elif c.kind == "require":
                detail = f"require {c.event}"
            elif c.kind == "before":
                detail = f"{c.prior} before {c.event}"
            elif c.kind in (*KINDS, "attested"):
                detail = _obligation(c, int(suffix), row, design)
            else:
                detail = f"{c.then} within {c.steps} steps of {c.event}"
            parts.append(f"{issue} ({detail})")
        elif kind == "miss":
            f = design.faults[int(suffix) - 1]
            parts.append(f"{issue} ({f.kind} on {f.domain or f.operation} never fired)")
        elif kind == "unexposed":
            f = design.faults[int(suffix) - 1]
            states = [
                e.exposure
                for e in row.events
                if e.kind == "inject" and e.rule == int(suffix)
            ]
            counts = ", ".join(
                f"{states.count(state)} {state}"
                for state in ("ineffective", "unknown")
                if state in states
            )
            # A late request that never completed is still a timeout.
            hint = "; call settle() before measuring" if f.kind == "late" else ""
            parts.append(
                f"{issue} ({f.kind} on {f.operation} never applied: {counts}{hint})"
            )
        else:
            parts.append(issue)
    return " ".join(parts)


def exit_code(run: Run | Exploration) -> int:
    """0 passed, 1 a check was violated, 3 evidence is incomplete (2 is bad input),
    for a run or an exploration."""
    return {"passed": 0, "violation": 1, "incomplete": 3}[run.verdict]


# Files a writer removes when its own set lacks them, so a folder reused for
# another kind of output, or without --sarif, keeps no stale comparison or
# SARIF log.
_DERIVED = (
    "comparison.json",
    "pool.json",
    "changes.json",
    "changes.xml",
    "changes.html",
    "report.sarif",
    "explore.sarif",
    "changes.sarif",
)


def _publish(
    directory: Path,
    outputs: dict[str, str],
    *,
    remove: Sequence[Path] = (),
) -> None:
    """Replace each output file whole, and remove stale derived files this set
    lacks, so a reused folder never mixes evidence from two invocations."""
    import uuid

    token = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    staged: list[tuple[Path, Path]] = []
    try:
        for name, content in outputs.items():
            temporary = directory / f".{name}.{token}.tmp"
            temporary.write_text(content, encoding="utf-8")
            staged.append((temporary, directory / name))
        for derived in _DERIVED:
            if derived not in outputs:
                (directory / derived).unlink(missing_ok=True)
        for temporary, final in staged:
            _replace_file(temporary, final)
        for stale in remove:
            stale.unlink(missing_ok=True)
    except BaseException:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)
        raise


# Windows refuses to replace a file while another process holds it open
# without delete sharing, as a virus scanner or a search indexer may for a
# moment after it was written. Such a replace is tried again after each of
# these waits, in seconds, 1.27 s in all; elsewhere it fails at once.
_REPLACE_WAITS = (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64)


def _replace_file(
    temporary: Path,
    final: Path,
    *,
    move: Callable[[Path, Path], None] = os.replace,
    sleep: Callable[[float], None] = time.sleep,
    windows: bool = os.name == "nt",
) -> None:
    """Replace ``final`` by ``temporary`` whole, waiting out a brief hold."""
    for wait in (*_REPLACE_WAITS, None):
        try:
            move(temporary, final)
            return
        except PermissionError:
            if not windows or wait is None:
                raise
            sleep(wait)


Output = Literal["report", "exploration", "pool", "comparison", "campaign"]

# The largest perturb.dev/v2 run.json and explore.json that Perturb 1.x wrote.
_SEMANTIC_LIMITS = {
    "run.json": 4 * 1024 * 1024,
    "explore.json": 2 * 4 * 1024 * 1024 + 65536,
}


def _constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def _is_semantic(path: Path, name: str) -> bool:
    """Whether ``path`` is a perturb.dev/v2 document within the size limit of
    ``name``, run.json or explore.json; a file that cannot be read or parsed as
    a JSON object is not."""
    limit = _SEMANTIC_LIMITS[name]
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            return False
        document = json.loads(
            data.removeprefix(b"\xef\xbb\xbf").decode("utf-8"),
            parse_constant=_constant,
        )
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(document, dict) and document.get("apiVersion") == "perturb.dev/v2"


def claim(directory: Path, output: Output) -> None:
    """Refuse ``directory`` when it holds another command's evidence that
    writing ``output`` there would mix with or remove. Each writer calls this
    first, and each command line calls it before it runs or reads anything, so
    a refused folder costs no work. ``output`` is ``"report"``,
    ``"exploration"``, ``"pool"``, ``"comparison"`` or ``"campaign"``. A
    perturb.dev/v2 run or search, which Perturb 1.x wrote, is refused by each
    that would replace its file."""
    if output not in _CLAIMS:
        raise ValueError(f"Unknown output {output!r}")
    if output != "campaign" and (directory / "campaign.json").exists():
        raise ValueError(
            f"{directory} holds campaign.json; write the {output} to another folder"
        )
    for what, name, kind in _CLAIMS[output]:
        path = directory / name
        if path.exists() and (kind == "any" or _is_semantic(path, name)):
            raise ValueError(
                f"{directory} holds {what}; write the {output} to another folder"
            )


# What each output refuses: a file of any kind, or only a perturb.dev/v2 one.
_CLAIMS: dict[str, tuple[tuple[str, str, Literal["any", "v2"]], ...]] = {
    "campaign": (
        ("run.json", "run.json", "any"),
        ("explore.json", "explore.json", "any"),
        ("pool.json", "pool.json", "any"),
        ("comparison.json", "comparison.json", "any"),
        ("changes.json", "changes.json", "any"),
        ("changes.xml", "changes.xml", "any"),
        ("changes.html", "changes.html", "any"),
    ),
    "report": (
        ("explore.json", "explore.json", "any"),
        ("a semantic run.json", "run.json", "v2"),
    ),
    "exploration": (
        ("run.json", "run.json", "any"),
        ("pool.json", "pool.json", "any"),
        ("a semantic explore.json", "explore.json", "v2"),
    ),
    "pool": (
        ("a run record", "run.json", "any"),
        ("an exploration", "explore.json", "any"),
    ),
    "comparison": (
        ("run.json", "run.json", "any"),
        ("pool.json", "pool.json", "any"),
        ("explore.json", "explore.json", "any"),
    ),
}


def report_pool(
    after: Sequence[Run],
    directory: Path,
    before: Sequence[Run] | None = None,
    *,
    bound: int | None = None,
    confidence: int = 9500,
) -> Pool:
    """Write pool.json for ``after`` and, with ``before``, comparison.json for the
    two pools. A folder that holds a run record or exploration is refused rather than mixed.
    ``bound`` and ``confidence`` add the assurance, as in :func:`pool`."""
    summary = pool(after, bound=bound, confidence=confidence)
    change = comparison(before, after) if before is not None else None
    claim(directory, "pool")
    directory.mkdir(parents=True, exist_ok=True)
    v3 = after[0].api_version == V3
    outputs = {
        "pool.json": canonical_json(summary) if v3 else json.dumps(summary, indent=2)
    }
    if change is not None:
        outputs["comparison.json"] = (
            canonical_json(change) if v3 else json.dumps(change, indent=2)
        )
    _publish(directory, outputs)
    return summary


def _finding(plan: Experiment, number: int) -> str:
    """finding-N.json as ``run`` reads it: indented when the file, with the
    platform's line ends, holds at most the 64 KiB a definition may take, else
    compact. A finding that does not fit even compact is refused (#62)."""
    definition = _ordered(plan.definition())
    if plan.api_version == V3:
        compact = canonical_json(definition)
        if len(compact) > 65536:
            raise ValueError(
                f"Finding {number} takes {len(compact)} bytes even compact, and run "
                "reads a definition of at most 65,536; nothing was written"
            )
        return compact
    indented = json.dumps(definition, indent=2)
    if len(indented) + indented.count("\n") * (len(os.linesep) - 1) <= 65536:
        return indented
    compact = json.dumps(definition, separators=(",", ":"))
    if len(compact) > 65536:
        raise ValueError(
            f"Finding {number} takes {len(compact)} bytes even compact, and run "
            "reads a definition of at most 65,536; nothing was written"
        )
    return compact


def report_exploration(
    exploration: Exploration,
    directory: Path,
    *,
    sarif: str | os.PathLike[str] | None = None,
) -> None:
    """Write explore.json, a standalone explore.html, junit.xml, a JUnit report
    in which each finding fails, and finding-N.json, one minimal definition
    that reproduces each finding. Each file is replaced whole and finding files
    of an earlier exploration are removed. A folder that holds a run record, a
    pool or a semantic search is refused rather than mixed, and a finding that
    ``run`` could not read is refused before anything is written. A
    perturb.dev/v3 explore.json is compact (#62). With ``sarif``, the
    path of the definition, explore.sarif holds the junit.xml cases as SARIF
    2.1.0 results located there (ADR 0082)."""
    claim(directory, "exploration")
    template = files("perturb").joinpath("explore.html").read_text(encoding="utf-8")
    if template.count("__PERTURB_DATA__") != 1:
        raise ValueError("Report template is incomplete; reinstall Perturb")
    outputs = {
        f"finding-{n}.json": _finding(plan, n)
        for n, plan in enumerate(exploration.findings, 1)
    }
    directory.mkdir(parents=True, exist_ok=True)
    document = exploration.document()
    compact = (
        canonical_json(document)
        if exploration.design.api_version == V3
        else json.dumps(document, separators=(",", ":"))
    )
    outputs["explore.html"] = template.replace(
        "__PERTURB_DATA__", compact.replace("<", r"\u003c")
    )
    outputs["junit.xml"] = _exploration_junit(exploration)
    if sarif is not None:
        outputs["explore.sarif"] = _sarif(_exploration_sarif(exploration), sarif)
    outputs["explore.json"] = (
        compact
        if exploration.design.api_version == V3
        else json.dumps(document, indent=2)
    )
    stale_findings = [
        stale
        for stale in directory.glob("finding-*.json")
        if re.fullmatch(r"finding-[0-9]+\.json", stale.name)
        and stale.name not in outputs
    ]
    _publish(directory, outputs, remove=stale_findings)


def report_search_comparison(
    before: Exploration,
    after: Exploration,
    directory: Path,
    *,
    sarif: str | os.PathLike[str] | None = None,
) -> SearchComparison:
    """Write changes.json, the :func:`compare_searches` document, changes.xml,
    a JUnit report in which a new finding fails, and changes.html, a standalone
    page that states what the command lines print. A folder that holds a run
    record, a pool or an exploration is refused rather than mixed. With
    ``sarif``, the path of the later exploration, changes.sarif holds the
    comparison as SARIF 2.1.0 results located there (ADR 0082)."""
    change = compare_searches(before, after)
    claim(directory, "comparison")
    template = files("perturb").joinpath("changes.html").read_text(encoding="utf-8")
    if template.count("__PERTURB_DATA__") != 1:
        raise ValueError("Report template is incomplete; reinstall Perturb")
    directory.mkdir(parents=True, exist_ok=True)
    compact = (
        canonical_json(change)
        if after.design.api_version == V3
        else json.dumps(change, separators=(",", ":"))
    )
    outputs = {
        "changes.json": (
            compact if after.design.api_version == V3 else json.dumps(change, indent=2)
        ),
        "changes.xml": _search_junit(change),
        "changes.html": template.replace(
            "__PERTURB_DATA__", compact.replace("<", r"\u003c")
        ),
    }
    if sarif is not None:
        outputs["changes.sarif"] = _sarif(_search_sarif(change), sarif)
    _publish(directory, outputs)
    return change


def report(
    after: Run,
    directory: Path,
    before: Run | None = None,
    *,
    sarif: str | os.PathLike[str] | None = None,
) -> None:
    """Write report.html, junit.xml, run.json, stats.json and, with ``before``,
    comparison.json. Each file is replaced whole; a stale comparison or pool is
    removed. A folder that holds an exploration or a semantic run is refused
    rather than mixed. With ``sarif``, the path of the definition or record
    the run came from, report.sarif holds the junit.xml cases as SARIF 2.1.0
    results located there (ADR 0082)."""
    change = comparison(before, after) if before else None
    claim(directory, "report")
    directory.mkdir(parents=True, exist_ok=True)
    template = files("perturb").joinpath("report.html").read_text(encoding="utf-8")
    document = after.document()
    page = {
        "before": before.document() if before else None,
        "after": document,
        "comparison": change,
    }
    embedded = (
        canonical_json(page)
        if after.api_version == V3
        else json.dumps(page, separators=(",", ":"))
    ).replace("<", r"\u003c")
    if template.count("__PERTURB_DATA__") != 1:
        raise ValueError("Report template is incomplete; reinstall Perturb")
    outputs = {"report.html": template.replace("__PERTURB_DATA__", embedded)}
    assurance = after.assurance
    # The arms already report violations and missing evidence; the assurance
    # adds an error only for a gate they cannot show (ADR 0027).
    gate = assurance is not None and assurance["reason"] in (
        "no_tolerance",
        "too_few",
    )
    counts = {
        "tests": str(len(after.results) + (assurance is not None)),
        "failures": str(sum(r.outcome == "Failed" for r in after.results)),
        "errors": str(
            sum(r.outcome not in ("Passed", "Failed") for r in after.results) + gate
        ),
    }
    if assurance is not None:
        counts["skipped"] = str(int(assurance["verdict"] != "passed" and not gate))
    suite = ET.Element("testsuite", {"name": after.name, **counts})
    for row in after.results:
        case = ET.SubElement(
            suite, "testcase", classname=after.target, name=f"{row.trial}-{row.arm}"
        )
        if row.outcome != "Passed":
            # A violation is a failure; missing evidence or a stopped arm is an error.
            tag = "failure" if row.outcome == "Failed" else "error"
            ET.SubElement(case, tag, message=row.outcome).text = ", ".join(row.issues)
    if assurance is not None:
        case = ET.SubElement(
            suite, "testcase", classname=after.target, name="assurance"
        )
        if assurance["verdict"] != "passed":
            ET.SubElement(
                case, "error" if gate else "skipped", message=str(assurance["reason"])
            ).text = _assurance_text(assurance)
    outputs["junit.xml"] = "<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(
        suite, encoding="unicode"
    )
    outputs["stats.json"] = (
        canonical_json(statistics(after))
        if after.api_version == V3
        else json.dumps(statistics(after), indent=2)
    )
    if change is not None:
        outputs["comparison.json"] = (
            canonical_json(change)
            if after.api_version == V3
            else json.dumps(change, indent=2)
        )
    if sarif is not None:
        outputs["report.sarif"] = _sarif(_run_sarif(after), sarif)
    # The record goes last: it is the evidence the other files are derived from.
    # It is compact, as the .NET SDK writes it, so that the largest record a run
    # can produce stays within its version's limit.
    outputs["run.json"] = (
        canonical_json(document)
        if after.api_version == V3
        else json.dumps(document, separators=(",", ":"))
    )
    _publish(directory, outputs)
