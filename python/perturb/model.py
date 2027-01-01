"""Portable definitions. Validate both wire inputs and SDK-created plans."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from ._encoding import canonical_object

VERSION = "perturb.dev/v1"
LEGACY = "perturb.dev/v1alpha1"
# The evidence contract of 2.0 (ADR 0092): every injection and commit names the
# call it belongs to, and every definition states its sampling.
V3 = "perturb.dev/v3"
# The preview of V3. perturb migrate reads its definitions; nothing else reads
# them, and nothing reads its records and searches.
PREVIEW = "perturb.dev/v3alpha1"
PREVIEW_DEFINITION = (
    f"{PREVIEW} was a preview of {V3}: run perturb migrate on this definition to "
    f"write it in {V3}"
)
PREVIEW_EVIDENCE = (
    f"{PREVIEW} evidence was a preview, and Perturb 1.20 was the last version to "
    "read it: run its definition again after perturb migrate"
)
UNSAMPLED = (
    f"A {V3} definition states its sampling, scripted or independent: add it, or "
    "run perturb migrate, which adds scripted"
)
SDK_VERSION = "2.0.0rc1"
DEADLINE_MS = 300000
# The most virtual milliseconds an arm's clock can reach (ADR 0030).
CLOCK_LIMIT = 86_400_000
LEGACY_BUILT_INS = frozenset({"fail", "timeout", "delay", "response_loss", "replace"})
# outage (v3 with domains, ADR 0030) takes down a declared domain rather
# than acting on the calls of one operation. late (v3, ADR 0064) times a
# write out and completes its request after the agent moved on. redeliver
# (v3, ADR 0066) delivers a write twice in a row.
BUILT_INS = LEGACY_BUILT_INS | {"defer", "outage", "late", "redeliver"}
Capability = Literal["read", "write", "call"]
# Where an effect acts on a call. Any number of admit effects run in order before
# the call is sent; at most one effect acts in each later phase. replace, late
# and redeliver are the built-in dispatch effects and response_loss the only
# acknowledge effect.
Phase = Literal["admit", "dispatch", "response", "acknowledge"]
# The phases a custom kind can declare (ADR 0023).
CustomPhase = Literal["admit", "dispatch", "response"]
# The order of the phases: a search puts a second effect on a call only in a
# later phase than the first (ADR 0066).
PHASES: tuple[Phase, ...] = ("admit", "dispatch", "response", "acknowledge")


def phase_of_kind(kind: str, declared: Mapping[str, Phase]) -> Phase:
    """The phase an effect of ``kind`` acts in: replace, late and redeliver
    at dispatch, response_loss at acknowledge, a custom kind where its host
    declared, and every other kind at admit (ADR 0023)."""
    if kind in ("replace", "late", "redeliver"):
        return "dispatch"
    if kind == "response_loss":
        return "acknowledge"
    return declared.get(kind, "admit")


# The most operations and custom kinds a perturb.dev/v3 record registers
# (ADR 0052).
MAX_OPERATIONS = 256
MAX_KINDS = 64
# How the trials of a v3 definition relate (ADR 0027): replays of one
# script, or independent samples of the system under test.
Sampling = Literal["scripted", "independent"]
Outcome = Literal[
    "Passed",
    "Failed",
    "Not Exercised",
    "Inconclusive",
    "Aborted",
    "Infrastructure Error",
]


def label(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z][A-Za-z0-9_.-]{0,63}", value
    ):
        raise ValueError(
            "Expected a short ASCII label starting with a letter, not a payload"
        )
    return value


def text(value: object, maximum: int) -> str:
    if not isinstance(value, str) or not re.fullmatch(f"[ -~]{{1,{maximum}}}", value):
        raise ValueError(f"Expected 1..{maximum} printable ASCII characters")
    return value


@dataclass(frozen=True)
class Registered:
    """What the host registered for a perturb.dev/v3 run or search
    (ADR 0052): the capability of each operation and the phase of each custom
    kind. A record lists them in ordinal order; they are declarations, which
    readers hold the design and the evidence to."""

    operations: Mapping[str, Capability]
    kinds: Mapping[str, CustomPhase]

    def document(self) -> dict[str, object]:
        return {
            "operations": dict(sorted(self.operations.items())),
            "kinds": dict(sorted(self.kinds.items())),
        }


def fingerprint(content: str) -> str:
    """Stable identifier for a prompt or schema without recording its content."""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return f"sha256:{digest[:16]}"


_SECRET_WORDS = frozenset(
    "key token secret password passwd pwd credential credentials sas signature "
    "cookie authorization bearer connectionstring".split()
)
_SECRET_ENDINGS = ("apikey", "accesskey", "accountkey", "token", "secret", "password")
_SECRET_VALUE = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_|"
    r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.|AKIA[0-9A-Z]{16}|xox[abprs]-|"
    r"-----BEGIN|(?i:accountkey=|sharedaccesssignature|sig=|password=|pwd=|bearer )|"
    r"ASIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|hf_[A-Za-z0-9]{30,}|"
    r"[rs]k_(?:live|test)_[0-9A-Za-z]{10,}|glpat-[0-9A-Za-z_-]{20,}|"
    r"npm_[A-Za-z0-9]{36}|[A-Za-z0-9+/]{86}==|"
    r"[A-Za-z][A-Za-z0-9+.-]*://[^/?#@ :]*:[^/?#@ ]+@"
)
# 32 bare hex digits are an Azure or service key under such keys, and a digest
# or an identifier elsewhere.
_HEX_KEYS = ("endpoint", "deployment", "resource", "account", "api", "service")
_HEX_VALUE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])")


def check_manifest(entries: Mapping[str, str]) -> dict[str, str]:
    """Validate host provenance labels. Values are recorded verbatim, so keys and
    values that look like credentials are refused; record a ``fingerprint`` instead."""
    if len(entries) > 32:
        raise ValueError("Record at most 32 manifest entries")
    for key, value in entries.items():
        if label(key).startswith("perturb."):
            raise ValueError("The perturb. manifest prefix is reserved")
        text(value, 128)
        parts = [part.lower() for part in re.split(r"[._-]", key)]
        if (
            any(
                part in _SECRET_WORDS or part.endswith(_SECRET_ENDINGS)
                for part in parts
            )
            or _SECRET_VALUE.search(value)
            or (
                any(word in key.lower() for word in _HEX_KEYS)
                and _HEX_VALUE.search(value)
            )
        ):
            raise ValueError(
                f"Manifest entry {key!r} looks like a credential; records keep "
                "manifest values verbatim, so leave it out or record fingerprint(value)"
            )
    return dict(entries)


def integer(value: object, low: int, high: int) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not low <= value <= high
    ):
        raise ValueError(f"Expected an integer from {low} to {high}")
    return value


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Remove duplicate JSON properties")
    return obj


def decode(text: str) -> dict[str, object]:
    try:
        obj = json.loads(text, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("JSON nesting too deep") from exc
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    return obj


def _read_definition(path: str | Path) -> dict[str, object]:
    with Path(path).open("rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("Experiment exceeds 64 KiB")
    return decode(data.decode("utf-8"))


def _fields(obj: object, required: str, optional: str = "") -> dict[str, object]:
    if (
        not isinstance(obj, dict)
        or not set(required.split()) <= obj.keys()
        or (obj.keys() - set(required.split()) - set(optional.split()))
        or None in obj.values()
    ):
        raise ValueError(
            f"Expected non-null fields: {required}; optional: {optional or 'none'}"
        )
    return obj


def _opt(obj: dict[str, object], key: str) -> str | None:
    return label(obj[key]) if key in obj else None


@dataclass(frozen=True)
class Fault:
    operation: str
    kind: str
    agent: str | None = None
    after: str | None = None
    invocation: int | None = None
    chance: int = 10000
    start: int = 1
    end: int = 256
    limit: int = 1
    ms: int | None = None
    value: str | None = None
    # outage only (ADR 0030): the declared domain it takes down, and the mark
    # that releases it. An outage has no operation; ``operation`` is empty.
    domain: str | None = None
    until: str | None = None
    # late only (v3, ADR 0064): how many later calls of the arm the
    # request waits for before it completes, unless ``ms`` times it instead.
    calls: int | None = None

    def __post_init__(self) -> None:
        # A late request that ms does not time waits for one later call unless
        # the rule says otherwise, as the canonical form writes it.
        if self.kind == "late" and self.ms is None and self.calls is None:
            object.__setattr__(self, "calls", 1)

    @classmethod
    def parse(
        cls, item: object, custom: frozenset[str] = frozenset(), legacy: bool = False
    ) -> Self:
        if isinstance(item, dict) and item.get("kind") == "outage":
            return cls._outage(item, legacy)
        obj = _fields(
            item,
            "kind operation",
            "agent after invocation chance start end limit ms value calls",
        )
        kind = label(obj["kind"])
        if legacy and kind not in LEGACY_BUILT_INS:
            raise ValueError(
                f"Fault kind {kind!r} needs apiVersion {VERSION}; "
                f"{LEGACY} has built-in kinds only"
            )
        if kind not in BUILT_INS | custom:
            raise ValueError(
                f"Unknown fault kind {kind!r}: use delay, timeout, fail, replace, "
                "response_loss, defer, outage, late or redeliver, or register a "
                "custom kind (custom= when loading, interventions= when running)"
            )
        if kind == "late":
            if "value" in obj:
                raise ValueError("Only replace needs value")
            if "ms" in obj and "calls" in obj:
                raise ValueError(
                    "A late request completes after calls later calls or after ms "
                    "virtual milliseconds, not both"
                )
        elif "calls" in obj:
            raise ValueError("Only late takes calls")
        elif (kind == "delay") != ("ms" in obj) or (kind == "replace") != (
            "value" in obj
        ):
            raise ValueError("Only delay needs ms; only replace needs value")
        start = integer(obj.get("start", 1), 1, 256)
        ms = None
        if "ms" in obj:
            top = CLOCK_LIMIT if kind == "late" else 1000 if legacy else 60000
            ms = integer(obj["ms"], 1, top)
        return cls(
            label(obj["operation"]),
            kind,
            _opt(obj, "agent"),
            _opt(obj, "after"),
            integer(obj["invocation"], 1, 256) if "invocation" in obj else None,
            integer(obj.get("chance", 10000), 0, 10000),
            start,
            integer(obj.get("end", 256), start, 256),
            integer(obj.get("limit", 1), 1, 256),
            ms,
            _opt(obj, "value"),
            calls=(
                integer(obj.get("calls", 1), 1, 256)
                if kind == "late" and ms is None
                else None
            ),
        )

    @classmethod
    def _outage(cls, item: dict[str, object], legacy: bool) -> Self:
        """An outage of a declared domain (ADR 0030). It begins before the
        arm's call ``start`` once its ``after`` mark is recorded and lasts
        until its ``until`` mark, ``ms`` virtual milliseconds, ``limit``
        failed calls or the arm's call ``end``, whichever comes first."""
        if legacy:
            raise ValueError(f"An outage needs apiVersion {V3}")
        obj = _fields(item, "kind domain", "after chance start end limit ms until")
        if integer(obj.get("chance", 10000), 0, 10000) != 10000:
            raise ValueError(
                "An outage has no chance: it begins when its start and mark are reached"
            )
        start = integer(obj.get("start", 1), 1, 256)
        after, until = _opt(obj, "after"), _opt(obj, "until")
        if after is not None and after == until:
            raise ValueError("An outage cannot begin and end at the same mark")
        return cls(
            "",
            "outage",
            None,
            after,
            None,
            10000,
            start,
            integer(obj.get("end", 256), start, 256),
            integer(obj.get("limit", 256), 1, 256),
            integer(obj["ms"], 1, CLOCK_LIMIT) if "ms" in obj else None,
            None,
            label(obj["domain"]),
            until,
        )


def _apart(a: Fault, b: Fault, max_calls: int) -> bool:
    """Whether two rules provably never select the same call. Conservative: it
    reads the fields, not the draws, so rules that never meet can still fail it.
    A rule's k-th invocation is at least the arm's k-th call, and every rule
    counts the calls of its own operation, agent and mark."""
    if a.chance == 0 or b.chance == 0:
        return True
    if a.agent is not None and b.agent is not None and a.agent != b.agent:
        return True
    a_first, a_last = max(a.start, a.invocation or 1), min(a.end, max_calls)
    b_first, b_last = max(b.start, b.invocation or 1), min(b.end, max_calls)
    if a_first > a_last or b_first > b_last or a_last < b_first or b_last < a_first:
        return True
    return (
        a.invocation is not None
        and b.invocation is not None
        and a.invocation != b.invocation
        and a.agent == b.agent
        and a.after == b.after
    )


@dataclass(frozen=True)
class Check:
    kind: str
    metric: str | None = None
    limit: int | None = None
    event: str | None = None
    prior: str | None = None
    reset: str | None = None
    then: str | None = None
    steps: int | None = None
    name: str | None = None
    reference: str | None = None
    # A committed check (v3): the write whose commits the metric names. A
    # calls check (v3, #77): the operation whose calls it bounds by max.
    # A reconciled check (v3, #78): the write whose commits the facts of
    # ``role`` must match.
    operation: str | None = None
    # Fact checks (v3, ADR 0026). count: how many facts of ``role`` an
    # arm has, from ``min`` to ``max`` in total, or at most ``max`` for each
    # value of the ``per`` slots.
    role: str | None = None
    min: int | None = None
    max: int | None = None
    per: tuple[str, ...] | None = None
    # permits: facts of ``grant`` roles are permits, ``consume`` roles use
    # one and ``revoke`` roles withdraw them, matched on the ``scope`` slots.
    grant: tuple[str, ...] | None = None
    consume: tuple[str, ...] | None = None
    revoke: tuple[str, ...] | None = None
    scope: tuple[str, ...] | None = None
    # A seal role: until the arm reports it complete, a decision that more
    # facts could change is unknown.
    closed: str | None = None
    # A min or max check that judges only controls (v3, ADR 0053): a
    # goal that the agent must reach without faults, which a treatment that
    # stops safely does not break.
    arm: str | None = None
    # A calls check (v3, #77) counts only this agent's calls of its
    # operation; None counts every agent's.
    agent: str | None = None

    @property
    def roles(self) -> tuple[str, ...]:
        """The fact roles a fact check reads, apart from its seal."""
        if self.kind in ("count", "reconciled"):
            return (str(self.role),)
        if self.kind == "permits":
            return (*(self.grant or ()), *(self.consume or ()), *(self.revoke or ()))
        return ()

    @classmethod
    def parse(cls, item: object, legacy: bool = False) -> Self:
        if not isinstance(item, dict):
            raise ValueError("Each check must be an object")
        kind = label(item.get("kind"))
        if kind == "committed":
            d = _fields(item, "kind operation metric")
            return cls(kind, label(d["metric"]), operation=label(d["operation"]))
        if kind == "calls":
            d = _fields(item, "kind operation max", "agent")
            return cls(
                kind,
                operation=label(d["operation"]),
                max=integer(d["max"], 0, 256),
                agent=_opt(d, "agent"),
            )
        if kind == "reconciled":
            d = _fields(item, "kind role operation", "closed")
            return cls(
                kind,
                operation=label(d["operation"]),
                role=label(d["role"]),
                closed=_opt(d, "closed"),
            )
        if kind == "count":
            d = _fields(item, "kind role", "min max per closed")
            low = integer(d["min"], 1, 64) if "min" in d else None
            high = integer(d["max"], 0, 64) if "max" in d else None
            if low is None and high is None:
                raise ValueError("A count check states min, max or both")
            if low is not None and high is not None and low > high:
                raise ValueError("A count check's min cannot exceed its max")
            per = _slots(d["per"]) if "per" in d else None
            if per is not None and (high is None or low is not None):
                raise ValueError(
                    "A count check bounds each group of per with max alone"
                )
            return cls(
                kind,
                role=label(d["role"]),
                min=low,
                max=high,
                per=per,
                closed=_opt(d, "closed"),
            )
        if kind == "permits":
            d = _fields(item, "kind grant consume", "revoke scope closed")
            grant, consume = _roles(d["grant"]), _roles(d["consume"])
            revoke = _roles(d["revoke"]) if "revoke" in d else None
            named = [*grant, *consume, *(revoke or ())]
            if len(set(named)) != len(named):
                raise ValueError(
                    "A permits check names each role once, as a grant, a use or "
                    "a withdrawal"
                )
            return cls(
                kind,
                grant=grant,
                consume=consume,
                revoke=revoke,
                scope=_slots(d["scope"]) if "scope" in d else None,
                closed=_opt(d, "closed"),
            )
        if kind in ("agrees", "changed"):
            if legacy:
                raise ValueError(f"Metric relations need apiVersion {VERSION}")
            d = _fields(item, "kind metric reference")
            metric, reference = label(d["metric"]), label(d["reference"])
            if metric == reference:
                raise ValueError("A metric cannot be its own reference")
            return cls(kind, metric, reference=reference)
        if kind in ("max", "min"):
            d = _fields(item, "kind metric limit", "arm")
            if "arm" in d and d["arm"] != "control":
                raise ValueError(
                    "A check judges every arm, or with arm control only the controls"
                )
            return cls(
                kind,
                label(d["metric"]),
                integer(d["limit"], 0, 1000000),
                arm="control" if "arm" in d else None,
            )
        if kind == "require":
            return cls(kind, event=label(_fields(item, "kind event")["event"]))
        if kind == "before":
            d = _fields(item, "kind event prior", "reset")
            return cls(
                kind,
                event=label(d["event"]),
                prior=label(d["prior"]),
                reset=_opt(d, "reset"),
            )
        if kind == "within":
            d = _fields(item, "kind event then steps")
            return cls(
                kind,
                event=label(d["event"]),
                then=label(d["then"]),
                steps=integer(d["steps"], 1, 256),
            )
        if kind == "evaluator":
            if legacy:
                raise ValueError(f"Evaluator checks need apiVersion {VERSION}")
            return cls(kind, name=label(_fields(item, "kind name")["name"]))
        if kind == "attested":
            if legacy:
                raise ValueError(f"Attested checks need apiVersion {V3}")
            return cls(kind, name=label(_fields(item, "kind name")["name"]))
        raise ValueError(
            "Expected max, min, require, before, within"
            + (
                ""
                if legacy
                else ", agrees, changed, evaluator, committed, calls, count, permits, "
                "reconciled or attested"
            )
        )


# The integer slots of a fact, in record order.
SLOTS = ("subject", "value", "revision", "actor", "unit", "source")


def _slots(value: object) -> tuple[str, ...]:
    names = tuple(label(v) for v in _items(value, len(SLOTS)))
    if len(set(names)) != len(names) or any(n not in SLOTS for n in names):
        raise ValueError(f"Name distinct fact slots from {', '.join(SLOTS)}")
    return names


def _roles(value: object) -> tuple[str, ...]:
    return tuple(label(v) for v in _items(value, 8))


@dataclass(frozen=True)
class Domain:
    """A failure domain of a v3 definition (ADR 0030): operations that
    an ``outage`` takes down together, such as a payment service and its
    status check."""

    name: str
    operations: tuple[str, ...]


def _domains(value: object) -> tuple[Domain, ...]:
    if not isinstance(value, dict) or not 1 <= len(value) <= 8:
        raise ValueError("Declare 1..8 domains, each a label for 1..16 operations")
    domains = []
    for name, members in value.items():
        operations = tuple(label(m) for m in _items(members, 16))
        if len(set(operations)) != len(operations):
            raise ValueError(f"Domain {name!r} names an operation twice")
        domains.append(Domain(label(name), operations))
    # The order of a map's keys means nothing: the canonical definition writes
    # the domains in the ordinal order of their names, so two definitions that
    # differ only in it are one executable design (#56).
    return tuple(sorted(domains, key=lambda d: d.name))


@dataclass(frozen=True)
class Declaration:
    """A fact role a v3 definition allows (ADR 0026). A slot without a
    range is 0. A seal has no slots: the system of record reports it, complete
    or not, when the history of the roles it closes ends."""

    role: str
    seal: bool = False
    subject: tuple[int, int] | None = None
    value: tuple[int, int] | None = None
    revision: tuple[int, int] | None = None
    actor: tuple[int, int] | None = None
    unit: tuple[int, int] | None = None
    source: tuple[int, int] | None = None

    @classmethod
    def parse(cls, item: object) -> Self:
        obj = _fields(item, "role", "seal " + " ".join(SLOTS))
        if "seal" in obj:
            if obj["seal"] is not True or any(s in obj for s in SLOTS):
                raise ValueError('A seal is {"role": ..., "seal": true}, without slots')
            return cls(label(obj["role"]), True)
        ranges: dict[str, tuple[int, int]] = {}
        for slot in SLOTS:
            if slot in obj:
                bounds = obj[slot]
                if not isinstance(bounds, list) or len(bounds) != 2:
                    raise ValueError(f"Declare {slot} as [low, high]")
                top = 1_000_000 if slot == "value" else 255
                low = integer(bounds[0], 0, top)
                ranges[slot] = (low, integer(bounds[1], low, top))
        return cls(
            label(obj["role"]),
            False,
            ranges.get("subject"),
            ranges.get("value"),
            ranges.get("revision"),
            ranges.get("actor"),
            ranges.get("unit"),
            ranges.get("source"),
        )

    def document(self) -> dict[str, object]:
        doc: dict[str, object] = {"role": self.role}
        if self.seal:
            doc["seal"] = True
        for slot in SLOTS:
            bounds = getattr(self, slot)
            if bounds is not None:
                doc[slot] = list(bounds)
        return doc


def _bind_facts(facts: tuple[Declaration, ...], checks: tuple[Check, ...]) -> None:
    """Each role is declared once, and a fact check reads declared roles and is
    closed by a declared seal."""
    roles = [d.role for d in facts]
    if len(set(roles)) != len(roles):
        raise ValueError("Declare each fact role once")
    seals = {d.role for d in facts if d.seal}
    for n, c in enumerate(checks, 1):
        for role in c.roles:
            if role not in roles or role in seals:
                raise ValueError(
                    f"Check {n} reads facts of {role!r}; declare it in facts, "
                    "not as a seal"
                )
        if c.closed is not None and c.closed not in seals:
            raise ValueError(
                f"Check {n} is closed by {c.closed!r}; declare it in facts "
                'with "seal": true'
            )


def _sampling(
    obj: dict[str, object],
) -> tuple[Sampling | None, int | None, int | None]:
    """The declared sampling, tolerance and confidence (ADR 0027), which V3
    requires and earlier contracts refuse. A tolerance needs independent trials
    and a confidence needs a tolerance; with one, the confidence defaults to
    9500 basis points."""
    if obj["apiVersion"] != V3:
        if obj.keys() & {"sampling", "tolerance", "confidence"}:
            raise ValueError(
                f"Sampling and tolerance need apiVersion {V3}: earlier records "
                "state no assurance"
            )
        return None, None, None
    if "sampling" not in obj:
        raise ValueError(UNSAMPLED)
    sampling = obj["sampling"]
    if sampling not in ("scripted", "independent"):
        raise ValueError("Use sampling scripted or independent")
    if "tolerance" in obj and sampling != "independent":
        raise ValueError(
            "A tolerance needs independent sampling: scripted trials repeat "
            "one path and rule out no failure rate"
        )
    if "confidence" in obj and "tolerance" not in obj:
        raise ValueError("A confidence needs a tolerance")
    if "tolerance" not in obj:
        return sampling, None, None
    return (
        "independent",
        integer(obj["tolerance"], 10, 9999),
        integer(obj.get("confidence", 9500), 5000, 9999),
    )


def _bind_domains(
    obj: dict[str, object], faults: tuple[Fault, ...]
) -> tuple[Domain, ...]:
    """The declared domains, and that each outage names one (ADR 0030)."""
    if obj["apiVersion"] != V3 and (
        "domains" in obj or any(f.kind == "outage" for f in faults)
    ):
        raise ValueError(
            f"Domains and outages need apiVersion {V3}: earlier records keep no "
            "virtual time"
        )
    domains = _domains(obj["domains"]) if "domains" in obj else ()
    names = {d.name for d in domains}
    for n, f in enumerate(faults, 1):
        if f.kind == "outage" and f.domain not in names:
            raise ValueError(
                f"Fault {n} takes down {f.domain!r}; declare it in domains"
            )
    return domains


def _items(value: object, maximum: int) -> list[object]:
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise ValueError(f"Expected an array with 1..{maximum} elements")
    return value


@dataclass(frozen=True)
class RecordedTurn:
    """One model request: tool calls, synthetic text, or a provider error."""

    tools: tuple[str, ...]
    unordered: bool = False
    error: Literal["provider"] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tools, tuple) or len(self.tools) > 16:
            raise ValueError("A recorded turn names at most 16 tools")
        if self.error is not None and (self.error != "provider" or self.tools):
            raise ValueError("A recorded error can only be a tool-free provider error")
        for tool in self.tools:
            label(tool)
        if not isinstance(self.unordered, bool):
            raise ValueError("A turn's unordered flag must be a boolean")
        if self.unordered and (
            not self.tools or self.tools != tuple(sorted(self.tools))
        ):
            raise ValueError("An unordered turn lists 1..16 tools in ordinal order")

    @classmethod
    def _parse(cls, value: object) -> Self:
        if isinstance(value, dict) and "error" in value:
            if _fields(value, "error")["error"] != "provider":
                raise ValueError("Expected a provider error")
            return cls((), error="provider")
        unordered = isinstance(value, dict)
        tools = _fields(value, "unordered")["unordered"] if unordered else value
        if not isinstance(tools, list) or len(tools) > 16:
            raise ValueError("Expected an array of at most 16 tools")
        return cls(tuple(tools), unordered)

    def _document(self) -> object:
        if self.error is not None:
            return {"error": self.error}
        return {"unordered": list(self.tools)} if self.unordered else list(self.tools)


@dataclass(frozen=True)
class RecordedScript:
    """Model decisions from both arms, without conversations or tool arguments."""

    operation: str
    control: tuple[RecordedTurn, ...]
    treatment: tuple[RecordedTurn, ...]

    def __post_init__(self) -> None:
        label(self.operation)
        for turns in (self.control, self.treatment):
            if (
                not isinstance(turns, tuple)
                or len(turns) > 256
                or not all(isinstance(turn, RecordedTurn) for turn in turns)
            ):
                raise ValueError("A script has at most 256 recorded turns per arm")

    @classmethod
    def parse(cls, value: object) -> Self:
        obj = _fields(value, "operation control treatment")

        def turns(raw: object) -> tuple[RecordedTurn, ...]:
            if not isinstance(raw, list) or len(raw) > 256:
                raise ValueError("Expected an array of at most 256 turns")
            return tuple(RecordedTurn._parse(turn) for turn in raw)

        return cls(
            label(obj["operation"]), turns(obj["control"]), turns(obj["treatment"])
        )

    def document(self) -> dict[str, object]:
        return {
            "operation": self.operation,
            "control": [turn._document() for turn in self.control],
            "treatment": [turn._document() for turn in self.treatment],
        }


@dataclass(frozen=True, slots=True)
class ProfileCase:
    """A semantic profile and one of its cases (perturb.dev/v3, ADR
    0028). The SDK's evaluator for the profile decides the definition's attested
    checks over the facts its host reports."""

    name: str
    case: str


@dataclass(frozen=True)
class _Profile:
    """What a profile fixes in a definition, and its SDK evaluator. Facts,
    decisions and events are typed in the layers above the model."""

    cases: tuple[str, ...]
    operations: Mapping[str, Capability]
    checks: Callable[[str], tuple[str, ...]]
    fault: Callable[[str], Fault]
    validate: Callable[[Any], None]
    decide: Callable[
        [str, tuple[Any, ...], tuple[Any, ...] | None, tuple[Any, ...]],
        tuple[Any, ...],
    ]


# Registered by the semantic modules when the package is imported. Their
# simulations need the engine, which the model cannot import.
_PROFILES: dict[str, _Profile] = {}


def _profile_case(
    obj: dict[str, object],
    target: object,
    faults: tuple[Fault, ...],
    checks: tuple[Check, ...],
    facts: tuple[Declaration, ...],
    sampling: Sampling | None,
) -> ProfileCase | None:
    """The profile a definition names, and what it fixes: the target, the one
    fault that delivers the case and the profile's attested checks, in order."""
    attested = sum(c.kind == "attested" for c in checks)
    if "profile" not in obj:
        if attested:
            raise ValueError(
                "An attested check needs a profile: the profile's SDK evaluator "
                "decides it"
            )
        return None
    if obj["apiVersion"] != V3:
        raise ValueError(
            f"A profile needs apiVersion {V3}: earlier records keep no facts"
        )
    d = _fields(obj["profile"], "name case")
    name, case = label(d["name"]), label(d["case"])
    spec = _PROFILES.get(name)
    if spec is None:
        known = ", ".join(sorted(_PROFILES))
        raise ValueError(f"Use one of the profiles {known}, not {name!r}")
    if case not in spec.cases:
        raise ValueError(f"Profile {name} has no case {case!r}")
    if facts:
        raise ValueError(
            f"Profile {name} declares its own facts; remove the definition's facts"
        )
    if target != name:
        raise ValueError(f"A definition of profile {name} targets {name!r}")
    names = spec.checks(case)
    if attested != len(checks) or tuple(c.name for c in checks) != names:
        raise ValueError(
            f"Profile {name} decides the attested checks {', '.join(names)}, "
            "in that order, and no others"
        )
    if faults != (spec.fault(case),):
        fault = spec.fault(case)
        raise ValueError(
            f"Profile {name} delivers case {case!r} with one fault: {fault.kind} "
            f"on {fault.operation!r} at invocation 1"
            + (f" with value {fault.value!r}" if fault.value is not None else "")
        )
    if sampling == "independent":
        raise ValueError(
            f"Profile {name} replays one scripted case; it cannot sample "
            "independent trials"
        )
    return ProfileCase(name, case)


@dataclass(frozen=True)
class Experiment:
    name: str
    target: str
    hypothesis: str
    faults: tuple[Fault, ...]
    checks: tuple[Check, ...]
    trials: int = 1
    seed: int = 0
    max_calls: int = 64
    deadline_ms: int = DEADLINE_MS
    # The evidence contract that runs of this definition record: VERSION
    # (also for a legacy definition) or V3.
    api_version: str = VERSION
    # v3 only: the fact roles its host reports (ADR 0026).
    facts: tuple[Declaration, ...] = ()
    # v3 only, which requires it (ADR 0027): whether trials replay one script or
    # sample the system independently, and for independent trials the failure
    # rate a pass must rule out and the confidence, both in basis points.
    sampling: Sampling | None = None
    tolerance: int | None = None
    confidence: int | None = None
    # v3 only (ADR 0028): the semantic profile whose SDK evaluator
    # decides the attested checks, and the case its one fault delivers.
    profile: ProfileCase | None = None
    # v3 only (ADR 0030): the failure domains its outages take down. A
    # definition that declares domains runs on a virtual clock and its records
    # state the time of every event.
    domains: tuple[Domain, ...] = ()
    script: RecordedScript | None = None

    @classmethod
    def load(cls, path: str | Path, *, custom: frozenset[str] = frozenset()) -> Self:
        return cls.parse(_read_definition(path), custom=custom)

    @classmethod
    def parse(cls, value: object, *, custom: frozenset[str] = frozenset()) -> Self:
        version = value.get("apiVersion") if isinstance(value, dict) else None
        if version == PREVIEW:
            raise ValueError(PREVIEW_DEFINITION)
        legacy = version == LEGACY
        obj = _fields(
            value,
            "apiVersion name target hypothesis trials seed faults checks",
            "max_calls"
            if legacy
            else "max_calls deadline_ms facts profile sampling tolerance confidence "
            "domains script",
        )
        if obj["apiVersion"] not in (VERSION, LEGACY, V3):
            raise ValueError(f"Use apiVersion {V3} or {VERSION}")
        hypothesis = obj["hypothesis"]
        if (
            not isinstance(hypothesis, str)
            or not hypothesis.strip()
            or not re.fullmatch("[ -~]{1,256}", hypothesis)
        ):
            raise ValueError(
                "State the hypothesis in 1..256 printable ASCII characters"
            )
        faults = tuple(
            Fault.parse(f, custom, legacy) for f in _items(obj["faults"], 16)
        )
        checks = tuple(Check.parse(c, legacy) for c in _items(obj["checks"], 32))
        if obj["apiVersion"] != V3 and any(c.arm is not None for c in checks):
            raise ValueError(
                f"A check that judges only controls needs apiVersion {V3}: earlier "
                "readers judge every check in every arm"
            )
        if obj["apiVersion"] != V3 and any(c.kind == "committed" for c in checks):
            raise ValueError(
                f"A committed check needs apiVersion {V3}: earlier records do not "
                "name the call that committed"
            )
        if obj["apiVersion"] != V3 and any(c.kind == "calls" for c in checks):
            raise ValueError(
                f"A calls check needs apiVersion {V3}: earlier readers do not know "
                "an arm that the call cap stopped after it broke one"
            )
        if obj["apiVersion"] != V3 and (
            "facts" in obj
            or any(c.kind in ("count", "permits", "reconciled") for c in checks)
        ):
            raise ValueError(
                f"Facts and fact checks need apiVersion {V3}: earlier records "
                "keep no facts"
            )
        if obj["apiVersion"] != V3 and any(f.kind == "late" for f in faults):
            raise ValueError(
                f"A late fault needs apiVersion {V3}: earlier records cannot show a "
                "request that completes after its call ended"
            )
        if obj["apiVersion"] != V3 and any(f.kind == "redeliver" for f in faults):
            raise ValueError(
                f"A redeliver fault needs apiVersion {V3}: earlier records cannot "
                "show two commits of one call"
            )
        facts = (
            tuple(Declaration.parse(d) for d in _items(obj["facts"], 32))
            if "facts" in obj
            else ()
        )
        _bind_facts(facts, checks)
        sampling, tolerance, confidence = _sampling(obj)
        profile = _profile_case(obj, obj["target"], faults, checks, facts, sampling)
        deadline_ms = integer(obj.get("deadline_ms", DEADLINE_MS), 100, 3600000)
        for n, f in enumerate(faults, 1):
            if (
                f.kind not in ("outage", "late")
                and f.ms is not None
                and f.ms >= deadline_ms
            ):
                raise ValueError(
                    f"Fault {n}: the delay must be shorter than deadline_ms"
                )
        domains = _bind_domains(obj, faults)
        script = None
        if "script" in obj:
            if obj["apiVersion"] != V3:
                raise ValueError(f"A recorded script needs apiVersion {V3}")
            script = RecordedScript.parse(obj["script"])
        for n, f in enumerate(faults, 1):
            if f.kind == "late" and f.ms is not None and not domains:
                raise ValueError(
                    f"Fault {n}: a late request timed by ms needs domains, which "
                    "keep the arm's virtual clock"
                )
        # Before any host binds operations: replace needs a read, and
        # response_loss, late, redeliver and a committed or reconciled check a
        # write.
        writes = {
            f.operation
            for f in faults
            if f.kind in ("response_loss", "late", "redeliver")
        } | {str(c.operation) for c in checks if c.kind in ("committed", "reconciled")}
        conflict = sorted({f.operation for f in faults if f.kind == "replace"} & writes)
        if conflict:
            raise ValueError(
                f"Operation {conflict[0]!r} cannot be both a read (replace) and a "
                "write (response_loss, late, redeliver, committed or reconciled)"
            )
        return cls(
            label(obj["name"]),
            label(obj["target"]),
            hypothesis,
            faults,
            checks,
            integer(obj["trials"], 1, 100),
            integer(obj["seed"], 0, 1000000),
            integer(obj.get("max_calls", 64), 1, 256),
            deadline_ms,
            V3 if obj["apiVersion"] == V3 else VERSION,
            facts,
            sampling,
            tolerance,
            confidence,
            profile,
            domains,
            script,
        )

    @property
    def timed(self) -> bool:
        """Whether runs keep a virtual clock in their records (ADR 0030)."""
        return bool(self.domains)

    def definition(self, version: str | None = None) -> dict[str, object]:
        """Expanded form, in the definition's own contract unless ``version``
        names another. The legacy form omits fields its contract did not have.

        It refuses a design it cannot express: a non-default deadline, a custom
        fault kind, a delay over 1,000 ms, metric relations or an evaluator check
        in the legacy form, and any change into or out of v3, whose runs
        record different evidence.
        """
        version = self.api_version if version is None else version
        if version not in (VERSION, LEGACY, V3):
            raise ValueError(f"Unsupported apiVersion {version!r}")
        if (version == V3) != (self.api_version == V3):
            raise ValueError(
                f"A {self.api_version} definition cannot be written as {version}"
            )
        fields = {
            k: v
            for k, v in vars(self).items()
            if k
            not in (
                "api_version",
                "facts",
                "profile",
                "sampling",
                "tolerance",
                "confidence",
                "domains",
                "script",
            )
        }
        if version == LEGACY:
            if (
                self.deadline_ms != DEADLINE_MS
                or any(
                    f.kind not in LEGACY_BUILT_INS or (f.ms or 0) > 1000
                    for f in self.faults
                )
                or any(
                    c.kind in ("evaluator", "agrees", "changed") for c in self.checks
                )
            ):
                raise ValueError(
                    f"{LEGACY} cannot express deadline_ms, custom fault kinds, defer, "
                    "delays over 1000 ms, metric relations or evaluator checks"
                )
            del fields["deadline_ms"]
        doc: dict[str, object] = {
            **fields,
            "apiVersion": version,
            "faults": [
                {
                    k: v
                    for k, v in vars(f).items()
                    if v is not None and not (k == "operation" and f.kind == "outage")
                }
                for f in self.faults
            ],
            "checks": [
                {
                    k: list(v) if isinstance(v, tuple) else v
                    for k, v in vars(c).items()
                    if v is not None
                }
                for c in self.checks
            ],
        }
        # The declarations follow the checks that read them; the sampling and
        # then the domains come last.
        ordered: dict[str, object] = {}
        for key, item in doc.items():
            ordered[key] = item
            if key == "checks" and self.facts:
                ordered["facts"] = [d.document() for d in self.facts]
        if self.profile is not None:
            ordered["profile"] = {"name": self.profile.name, "case": self.profile.case}
        for key in ("sampling", "tolerance", "confidence"):
            if getattr(self, key) is not None:
                ordered[key] = getattr(self, key)
        if self.domains:
            ordered["domains"] = {d.name: list(d.operations) for d in self.domains}
        if self.script is not None:
            if version != V3:
                raise ValueError(f"A recorded script needs apiVersion {V3}")
            if not isinstance(self.script, RecordedScript):
                raise ValueError("A script must be a RecordedScript")
            ordered["script"] = self.script.document()
        return canonical_object(ordered) if version == V3 else ordered

    def validate(
        self,
        target: str,
        operations: Mapping[str, Capability],
        *,
        custom: frozenset[str] = frozenset(),
        evaluators: frozenset[str] = frozenset(),
        phases: Mapping[str, Phase] | None = None,
    ) -> None:
        """Bind the definition to a target, its operations and the host's
        registrations. ``phases`` maps custom kinds to the phase their effect
        acts in (``admit`` when absent); a v3 definition whose rules could
        put two effects in one later phase of one call is refused."""
        if custom & BUILT_INS:
            raise ValueError("Custom interventions cannot override built-in effects")
        for name in sorted(custom):
            label(name)
        declared = dict(phases or {})
        for kind, phase in declared.items():
            if kind not in custom:
                raise ValueError(f"{kind!r} has a phase but is not a custom kind")
            if phase not in ("admit", "dispatch", "response"):
                raise ValueError(
                    f"{kind!r} must act in admit, dispatch or response, not {phase!r}"
                )
        self.parse(self.definition(), custom=custom)
        if target != self.target:
            raise ValueError(
                f"The definition targets {self.target!r}, not {target!r}; "
                "select the matching scenario"
            )
        for name, capability in operations.items():
            label(name)
            if capability not in ("read", "write", "call"):
                raise ValueError(f"Declare {name!r} as read, write or call")
        if self.api_version == V3 and (
            len(operations) > MAX_OPERATIONS or len(custom) > MAX_KINDS
        ):
            raise ValueError(
                f"Register at most {MAX_OPERATIONS} operations and {MAX_KINDS} "
                "custom kinds, the most a record lists"
            )
        if self.profile is not None:
            fixed = _PROFILES[self.profile.name].operations
            if dict(operations) != dict(fixed):
                raise ValueError(
                    f"Profile {self.profile.name} reads its facts from the "
                    "operations "
                    + ", ".join(f"{k} ({v})" for k, v in fixed.items())
                    + "; register exactly those"
                )
        for d in self.domains:
            for member in d.operations:
                if member not in operations:
                    raise ValueError(
                        f"Domain {d.name!r} names {member!r}; register that "
                        "operation before running"
                    )
        if self.script is not None:
            turns = self.script.control + self.script.treatment
            for operation in (
                self.script.operation,
                *(tool for turn in turns for tool in turn.tools),
            ):
                if operation not in operations:
                    raise ValueError(
                        f"Script names {operation!r}; register that operation "
                        "before running"
                    )
        for n, f in enumerate(self.faults, 1):
            if f.kind == "outage":
                continue
            if f.operation not in operations:
                raise ValueError(
                    f"Fault {n} targets {f.operation!r}; register that operation "
                    "before running"
                )
            cap = operations[f.operation]
            if f.kind == "response_loss" and cap != "write":
                raise ValueError(
                    f"Fault {n}: response_loss requires a write with a commit receipt"
                )
            if f.kind == "late" and cap != "write":
                raise ValueError(
                    f"Fault {n}: late requires a write with a commit receipt"
                )
            if f.kind == "redeliver" and cap != "write":
                raise ValueError(
                    f"Fault {n}: redeliver requires a write with a commit receipt"
                )
            if f.kind == "replace" and cap != "read":
                raise ValueError(
                    f"Fault {n}: replace requires a read boundary returning a label"
                )
            if f.kind != "late" and f.ms is not None and f.ms >= self.deadline_ms:
                raise ValueError(
                    f"Fault {n}: the delay must be shorter than deadline_ms"
                )
        named = [c.name for c in self.checks if c.kind == "evaluator"]
        for n, c in enumerate(self.checks, 1):
            if c.kind == "evaluator" and c.name not in evaluators:
                raise ValueError(
                    f"Check {n} uses evaluator {c.name!r}; register it with the SDK "
                    "(the CLIs cannot run evaluators)"
                )
            if (
                c.kind in ("committed", "reconciled")
                and operations.get(str(c.operation)) != "write"
            ):
                raise ValueError(
                    f"Check {n}: {c.kind} names {c.operation!r}, which must be a "
                    "registered write"
                )
            if c.kind == "calls" and c.operation not in operations:
                raise ValueError(
                    f"Check {n}: calls names {c.operation!r}; register that "
                    "operation before running"
                )
        unused = sorted(evaluators - set(named))
        if unused:
            raise ValueError(
                f"Evaluator {unused[0]!r} is registered but no check uses it; add "
                f'{{"kind": "evaluator", "name": "{unused[0]}"}} to the checks'
            )
        if self.api_version == V3:
            self._phases(declared)

    def _phases(self, declared: Mapping[str, Phase]) -> None:
        """Refuse two rules that can act in one later phase of one call. Only a
        custom kind and redeliver continue past their phase; replace, late and
        response_loss end the call, so a later rule never acts after them."""

        def phase(kind: str) -> Phase:
            return phase_of_kind(kind, declared)

        for i, a in enumerate(self.faults, 1):
            shared = phase(a.kind)
            if shared == "admit" or (a.kind in BUILT_INS and a.kind != "redeliver"):
                continue
            for j, b in enumerate(self.faults[i:], i + 1):
                if (
                    b.operation == a.operation
                    and phase(b.kind) == shared
                    and not _apart(a, b, self.max_calls)
                ):
                    raise ValueError(
                        f"Faults {i} ({a.kind}) and {j} ({b.kind}) can act in the "
                        f"{shared} phase of one call of {a.operation!r}, where only "
                        "one effect can; aim them at different invocations, agents "
                        "or call windows"
                    )
