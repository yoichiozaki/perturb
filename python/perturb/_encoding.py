"""Canonical v3 evidence bytes (ADR 0080); older writers keep their encoding."""

import json
from collections.abc import Mapping
from math import isfinite
from typing import cast

_DESIGN = (
    "apiVersion name target hypothesis faults checks facts trials seed max_calls "
    "deadline_ms profile sampling tolerance confidence domains script"
)
_RUN = "apiVersion name target variant results design registered verdict assurance manifest"
_SEARCH = (
    "apiVersion name target variant depth budget work control complete halt stoppedAt verdict candidates "
    "findings varied boundary design registered manifest"
)
_STATISTICS = "planned treated suppressed evaluated failed excluded distinct failure_rate wilson95"
_SIDE = "variant depth budget work control complete halt verdict candidates findings"
_ROW = "trial arm outcome issues metrics events facts decisions"
_CHANGE = "finding faults issues before after by"
_RULE = "operation kind agent after invocation chance start end limit ms value domain until calls"
_ROOTS = (
    ("hypothesis", _DESIGN),
    (
        "persisting",
        "name target before after verdict new persisting moved masked unsearched fixed unresolved lost reasons registered manifest",
    ),
    ("candidates", _SEARCH),
    ("planned", _STATISTICS),
    ("seeds", "runs seeds verdicts verdict statistics warnings assurance"),
    (
        "newcombe95",
        "before after difference newcombe95 verdict method warnings paired registered",
    ),
    ("comparison", "before after comparison"),
    ("", _RUN),
)
_MEMBERS = {
    "design": _DESIGN,
    "faults[]": "operation kind agent invocation domain start limit ms value until calls",
    "checks[]": "kind metric limit event prior reset then steps name reference operation role min max per grant consume revoke scope closed arm agent",
    "profile": "name case",
    "script": "operation control treatment",
    "results[]": _ROW,
    "evidence[]": _ROW,
    "baseline[]": _ROW,
    "rows[]": _ROW,
    "events[]": "seq kind name agent rule call stop exposure gather time",
    "facts[]": "role seal subject value revision actor unit source complete anchor call",
    "decisions[]": "passed reason fact reference",
    "registered": "operations kinds added removed",
    "added": "operations kinds",
    "removed": "operations kinds",
    "assurance": "bound confidence evaluated failed required verdict reason",
    "candidates[]": "faults verdict treatments exposures exposed issues evidence",
    "treatments": "passed failed missed",
    "exposures[]": "applied ineffective unknown",
    "varied[]": "after operation agent invocation trials",
    "boundary": "baseline extended calls alone eligible attempted passed violation incomplete ineffective exposed omitted",
    "extended[]": "after rows",
    "calls[]": "after operation agent invocation ordinal capability committed concurrent offers phase",
    "omitted": "incompatible superset varied alone budget stopped size",
    "before": _SIDE + " " + _STATISTICS,
    "after": _SIDE + " " + _STATISTICS,
    **{
        key + "[]": _CHANGE
        for key in ("new", "persisting", "masked", "unsearched", "fixed", "unresolved")
    },
    "lost[]": "faults operation agent invocation trials",
    "moved[]": "finding faults issues before after earlier",
    "earlier": "finding faults",
    "manifest[]": "entry before after",
    "statistics": _STATISTICS,
    "comparison": "before after difference newcombe95 verdict method warnings paired registered",
    "paired": "pairs both before_only after_only neither difference newcombe95 mcnemar_p verdict",
}


def _keys(value: Mapping[str, object], path: str, parent: str) -> list[str]:
    keys = sorted(value, key=lambda k: k.encode("utf-16-be", "surrogatepass"))
    order = (
        next(fields for key, fields in _ROOTS if not key or key in value)
        if not path
        else _RUN
        if path in ("before", "after") and "apiVersion" in value
        else _RULE
        if path == "faults[]" and parent in ("", "design")
        else _MEMBERS.get(path, "")
    )
    head = [key for key in order.split() if key in value]
    keys = head + [key for key in keys if key not in head]
    if order and "apiVersion" in keys:
        keys.remove("apiVersion")
        keys.insert(0, "apiVersion")
    if path == "" and isinstance(value.get("manifest"), Mapping):
        keys.remove("manifest")
        keys.append("manifest")
    return keys


def canonical_document(value: object, path: str = "", parent: str = "") -> object:
    if isinstance(value, Mapping):
        return {
            key: canonical_document(value[key], key, path)
            for key in _keys(value, path, parent)
        }
    if isinstance(value, (list, tuple)):
        return [canonical_document(item, path + "[]", parent) for item in value]
    return value


def canonical_object(value: Mapping[str, object]) -> dict[str, object]:
    return cast(dict[str, object], canonical_document(value))


def _number(value: float) -> str:
    if not isfinite(value):
        raise ValueError("Evidence holds finite numbers only")
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    text = repr(abs(value)).lower()
    mantissa, _, scale = text.partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = whole + fraction
    leading = len(digits) - len(digits.lstrip("0"))
    power = len(whole) + int(scale or "0") - leading - 1
    digits = digits[leading:].rstrip("0")
    if power < -6 or power >= 21:
        tail = "." + digits[1:] if len(digits) > 1 else ""
        return f"{sign}{digits[0]}{tail}e{'+' if power >= 0 else '-'}{abs(power)}"
    if power < 0:
        return f"{sign}0.{('0' * (-power - 1))}{digits}"
    head = digits[: power + 1].ljust(power + 1, "0")
    tail = digits[power + 1 :]
    return sign + head + ("." + tail if tail else "")


def canonical_json(value: object) -> str:
    def encode(item: object) -> str:
        if isinstance(item, Mapping):
            return (
                "{"
                + ",".join(
                    json.dumps(key, ensure_ascii=True) + ":" + encode(part)
                    for key, part in item.items()
                )
                + "}"
            )
        if isinstance(item, (list, tuple)):
            return "[" + ",".join(encode(part) for part in item) + "]"
        if isinstance(item, float):
            return _number(item)
        return json.dumps(
            item, ensure_ascii=True, separators=(",", ":"), allow_nan=False
        )

    return encode(canonical_document(value))
