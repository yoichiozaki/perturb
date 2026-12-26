"""Portable definitions. Validate both wire inputs and SDK-created plans."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

VERSION = "perturb.dev/v1"
LEGACY = "perturb.dev/v1alpha1"
# Opt-in evidence contract for 2.0: every injection and commit names the call
# it belongs to. The fields of a definition are the same as in v1.
V3 = "perturb.dev/v3alpha1"
SDK_VERSION = "1.0.0"
DEADLINE_MS = 300000
LEGACY_BUILT_INS = frozenset({"fail", "timeout", "delay", "response_loss", "replace"})
BUILT_INS = LEGACY_BUILT_INS | {"defer"}
Capability = Literal["read", "write", "call"]
# Where an effect acts on a call. Any number of admit effects run in order before
# the call is sent; at most one effect acts in each later phase. replace is the
# built-in dispatch effect and response_loss the only acknowledge effect.
Phase = Literal["admit", "dispatch", "response", "acknowledge"]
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
    r"-----BEGIN|(?i:accountkey=|sharedaccesssignature|sig=|password=|pwd=|bearer )"
)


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
        if any(
            part in _SECRET_WORDS or part.endswith(_SECRET_ENDINGS) for part in parts
        ) or _SECRET_VALUE.search(value):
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

    @classmethod
    def parse(
        cls, item: object, custom: frozenset[str] = frozenset(), legacy: bool = False
    ) -> Self:
        obj = _fields(
            item,
            "kind operation",
            "agent after invocation chance start end limit ms value",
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
                "response_loss or defer, or register a custom kind (custom= when "
                "loading, interventions= when running)"
            )
        if (kind == "delay") != ("ms" in obj) or (kind == "replace") != (
            "value" in obj
        ):
            raise ValueError("Only delay needs ms; only replace needs value")
        start = integer(obj.get("start", 1), 1, 256)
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
            integer(obj["ms"], 1, 1000 if legacy else 60000) if "ms" in obj else None,
            _opt(obj, "value"),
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
    # A committed check (v3alpha1): the write whose commits the metric names.
    operation: str | None = None

    @classmethod
    def parse(cls, item: object, legacy: bool = False) -> Self:
        if not isinstance(item, dict):
            raise ValueError("Each check must be an object")
        kind = label(item.get("kind"))
        if kind == "committed":
            d = _fields(item, "kind operation metric")
            return cls(kind, label(d["metric"]), operation=label(d["operation"]))
        if kind in ("agrees", "changed"):
            if legacy:
                raise ValueError(f"Metric relations need apiVersion {VERSION}")
            d = _fields(item, "kind metric reference")
            metric, reference = label(d["metric"]), label(d["reference"])
            if metric == reference:
                raise ValueError("A metric cannot be its own reference")
            return cls(kind, metric, reference=reference)
        if kind in ("max", "min"):
            d = _fields(item, "kind metric limit")
            return cls(kind, label(d["metric"]), integer(d["limit"], 0, 1000000))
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
        raise ValueError(
            "Expected max, min, require, before, within"
            + ("" if legacy else ", agrees, changed, evaluator or committed")
        )


def _items(value: object, maximum: int) -> list[object]:
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise ValueError(f"Expected an array with 1..{maximum} elements")
    return value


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

    @classmethod
    def load(cls, path: str | Path, *, custom: frozenset[str] = frozenset()) -> Self:
        with Path(path).open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError("Experiment exceeds 64 KiB")
        return cls.parse(decode(data.decode("utf-8")), custom=custom)

    @classmethod
    def parse(cls, value: object, *, custom: frozenset[str] = frozenset()) -> Self:
        legacy = isinstance(value, dict) and value.get("apiVersion") == LEGACY
        obj = _fields(
            value,
            "apiVersion name target hypothesis trials seed faults checks",
            "max_calls" if legacy else "max_calls deadline_ms",
        )
        if obj["apiVersion"] not in (VERSION, LEGACY, V3):
            raise ValueError(f"Use apiVersion {VERSION}")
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
        if obj["apiVersion"] != V3 and any(c.kind == "committed" for c in checks):
            raise ValueError(
                f"A committed check needs apiVersion {V3}: earlier records do not "
                "name the call that committed"
            )
        deadline_ms = integer(obj.get("deadline_ms", DEADLINE_MS), 100, 3600000)
        for n, f in enumerate(faults, 1):
            if f.ms is not None and f.ms >= deadline_ms:
                raise ValueError(
                    f"Fault {n}: the delay must be shorter than deadline_ms"
                )
        conflict = sorted(
            {f.operation for f in faults if f.kind == "replace"}
            & {f.operation for f in faults if f.kind == "response_loss"}
        )
        if conflict:
            raise ValueError(
                f"Operation {conflict[0]!r} cannot use both replace (read) "
                "and response_loss (write)"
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
        )

    def definition(self, version: str | None = None) -> dict[str, object]:
        """Expanded form, in the definition's own contract unless ``version``
        names another. The legacy form omits fields its contract did not have.

        It refuses a design it cannot express: a non-default deadline, a custom
        fault kind, a delay over 1,000 ms, metric relations or an evaluator check
        in the legacy form, and any change into or out of v3alpha1, whose runs
        record different evidence.
        """
        version = self.api_version if version is None else version
        if version not in (VERSION, LEGACY, V3):
            raise ValueError(f"Unsupported apiVersion {version!r}")
        if (version == V3) != (self.api_version == V3):
            raise ValueError(
                f"A {self.api_version} definition cannot be written as {version}"
            )
        fields = {k: v for k, v in vars(self).items() if k != "api_version"}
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
        return {
            **fields,
            "apiVersion": version,
            "faults": [
                {k: v for k, v in vars(f).items() if v is not None} for f in self.faults
            ],
            "checks": [
                {k: v for k, v in vars(c).items() if v is not None} for c in self.checks
            ],
        }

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
        acts in (``admit`` when absent); a v3alpha1 definition whose rules could
        put two effects in one later phase of one call is refused."""
        if custom & BUILT_INS:
            raise ValueError("Custom interventions cannot override built-in effects")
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
        for n, f in enumerate(self.faults, 1):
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
            if f.kind == "replace" and cap != "read":
                raise ValueError(
                    f"Fault {n}: replace requires a read boundary returning a label"
                )
            if f.ms is not None and f.ms >= self.deadline_ms:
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
            if c.kind == "committed" and operations.get(str(c.operation)) != "write":
                raise ValueError(
                    f"Check {n}: committed names {c.operation!r}, which must be a "
                    "registered write"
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
        custom kind continues past its phase; replace and response_loss end the
        call, so a later rule never acts after them."""

        def phase(kind: str) -> Phase:
            if kind == "replace":
                return "dispatch"
            if kind == "response_loss":
                return "acknowledge"
            return declared.get(kind, "admit")

        for i, a in enumerate(self.faults, 1):
            shared = phase(a.kind)
            if shared == "admit" or a.kind in BUILT_INS:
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
