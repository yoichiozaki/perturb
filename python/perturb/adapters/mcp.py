"""Operations for the tools of a Model Context Protocol server.

An MCP server states in each tool's annotations whether the tool changes its
environment: ``readOnlyHint: true`` says that it does not, and the protocol
assumes that a tool without that hint may. :func:`operations` turns a server's
tool list into the operations a scenario registers, so a host does not restate
them, and an exploration offers ``response_loss`` on every tool that the server
does not mark read-only. A write still needs a commit probe in the tool adapter
that runs it. It is the Python counterpart of the C# ``McpTools.Operations`` and
needs no MCP package.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ..model import Capability, label


def operations(
    tools: object, *, registered: Mapping[str, Capability] | None = None
) -> dict[str, Capability]:
    """The operations for ``tools``, after those in ``registered``: ``read`` for a
    tool annotated ``readOnlyHint: true`` and ``write`` for any other.

    ``tools`` is a ``tools/list`` result or its list of tools, as wire JSON or as
    the ``mcp`` package's objects. A result with a ``nextCursor`` is one page of
    several and is refused; pass every page's tools. Each tool's name must be an
    operation name, a letter followed by up to 63 letters, digits, ``_``, ``.``
    or ``-``, and appear once; rename a tool on the client otherwise. A tool that
    ``registered`` names as a ``call`` stays one, as for a write whose effect the
    host cannot observe; one that it names as the other of ``read`` and ``write``
    is refused, because the host and the server disagree about whether it writes.
    """
    found: dict[str, Capability] = {}
    for n, tool in enumerate(_tools(tools), 1):
        name, hint = _tool(tool, n)
        if name in found:
            raise ValueError(f"MCP tool {name!r} is listed twice")
        found[name] = "read" if hint is True else "write"
    merged = dict(registered or {})
    for name, capability in found.items():
        known = merged.get(name)
        if known == "call":
            continue
        if known is not None and known != capability:
            raise ValueError(
                f"{name!r} is registered as a {known}, but the server annotates "
                f"it as a {capability}"
            )
        merged[name] = capability
    return merged


def _tools(tools: object) -> list[object]:
    if isinstance(tools, Mapping):
        cursor, listed = tools.get("nextCursor"), tools.get("tools")
    elif hasattr(tools, "tools"):
        cursor, listed = getattr(tools, "next_cursor", None), tools.tools
        cursor = cursor if cursor is not None else getattr(tools, "nextCursor", None)
    else:
        cursor, listed = None, tools
    if cursor is not None:
        raise ValueError("A tools/list result with nextCursor is one page of several")
    if isinstance(listed, (str, bytes, Mapping)) or not isinstance(listed, Iterable):
        raise ValueError("Expected a tools/list result or a list of MCP tools")
    return list(listed)


def _tool(tool: object, n: int) -> tuple[str, bool | None]:
    annotations: Any
    if isinstance(tool, Mapping):
        name, annotations = tool.get("name"), tool.get("annotations")
        if annotations is not None and not isinstance(annotations, Mapping):
            raise ValueError(f"MCP tool {n} has annotations that are not an object")
        hint = None if annotations is None else annotations.get("readOnlyHint")
    else:
        name, annotations = (
            getattr(tool, "name", None),
            getattr(tool, "annotations", None),
        )
        hint = (
            None
            if annotations is None
            else getattr(
                annotations,
                "read_only_hint",
                getattr(annotations, "readOnlyHint", None),
            )
        )
    try:
        checked = label(name)
    except ValueError:
        raise ValueError(
            f"MCP tool {n} needs a name that is an operation name: a letter, then up "
            "to 63 letters, digits, '_', '.' or '-'"
        ) from None
    if hint is not None and not isinstance(hint, bool):
        raise ValueError(
            f"MCP tool {checked!r} has a readOnlyHint that is not a boolean"
        )
    return checked, hint
