"""The ledger of a purchasing department, its system of record, served over the
Model Context Protocol: ``debit`` takes a purchase request's amount, and
``status`` says whether a request has a debit. Production code serves it over
Streamable HTTP; tests serve the same server in their own process.

The module knows nothing about agents or about any test framework."""

from __future__ import annotations

from dataclasses import dataclass, field

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

# The answers of ``status``.
DEBITED = "debited"
NONE = "none"


@dataclass
class Ledger:
    """The debits, in the order they were posted: a request and its amount in
    minor units. Nothing deduplicates them; a request debited twice pays twice."""

    debits: list[tuple[str, int]] = field(default_factory=list)

    def debit(self, request: str, amount: int) -> str:
        """Post a debit and return its id."""
        self.debits.append((request, amount))
        return f"debit-{len(self.debits)}"

    def status(self, request: str) -> str:
        return DEBITED if any(r == request for r, _ in self.debits) else NONE


def ledger_server(ledger: Ledger) -> MCPServer:
    """An MCP server with the ledger's tools, annotated read-only except the
    write."""
    server = MCPServer("ledger")

    async def debit(request: str, amount: int) -> str:
        """Debit a purchase request's amount, in minor units, and return the
        debit's id."""
        return ledger.debit(request, amount)

    async def status(request: str) -> str:
        """Return 'debited' if the purchase request has a debit, otherwise
        'none'."""
        return ledger.status(request)

    server.add_tool(debit, annotations=ToolAnnotations(read_only_hint=False))
    server.add_tool(status, annotations=ToolAnnotations(read_only_hint=True))
    return server
