"""One test definition in two contracts (ADR 0092): perturb.dev/v3 states its
sampling, which an earlier contract refuses."""

from typing import Any

from perturb.model import V3


def under(version: str, definition: dict[str, Any]) -> dict[str, Any]:
    """``definition`` in ``version``, with scripted sampling in v3 alone."""
    rest = {k: v for k, v in definition.items() if k not in ("apiVersion", "sampling")}
    sampled = {"sampling": "scripted"} if version == V3 else {}
    return {"apiVersion": version, **rest, **sampled}


def contract(version: str) -> dict[str, Any]:
    """The fields of an ``Experiment`` built in code for ``version``."""
    return {
        "api_version": version,
        "sampling": "scripted" if version == V3 else None,
    }
