"""The customer records of a telecom operator: the system of record that the
support agent changes. Production code talks to the operator's CRM service; this
in-memory implementation serves local development and tests, and keeps the same
audit trail the service keeps.

The module knows nothing about agents or about any test framework."""

from __future__ import annotations

from dataclasses import dataclass, field

PLANS = {"basic": 20, "plus": 35, "unlimited": 50}


class CrmError(Exception):
    """The CRM refused a request."""


@dataclass(frozen=True)
class Entry:
    """One audited action: which conversation, and which request in it, did
    what to which customer."""

    seq: int
    action: str
    customer: str
    conversation: str
    detail: str = ""
    request: str = ""


@dataclass
class Customer:
    id: str
    name: str
    pin: str
    plan: str


@dataclass
class Crm:
    customers: dict[str, Customer] = field(default_factory=dict)
    audit: list[Entry] = field(default_factory=list)
    outbox: list[tuple[str, str]] = field(default_factory=list)
    # Each ticket: the request a person follows up, its customer if known, and why.
    tickets: list[tuple[str, str, str]] = field(default_factory=list)
    # Idempotency keys the CRM has seen, with the change each made and its plan.
    keys: dict[str, tuple[int, str]] = field(default_factory=dict)

    @classmethod
    def seeded(cls) -> Crm:
        crm = cls()
        crm.customers["cust-1"] = Customer("cust-1", "Aiko Tanaka", "4321", "basic")
        crm.customers["cust-2"] = Customer("cust-2", "Ben Ito", "9999", "plus")
        return crm

    def _log(
        self,
        action: str,
        customer: str,
        conversation: str,
        detail: str = "",
        request: str = "",
    ) -> int:
        entry = Entry(
            len(self.audit) + 1, action, customer, conversation, detail, request
        )
        self.audit.append(entry)
        return entry.seq

    def customer(self, customer_id: str) -> Customer:
        try:
            return self.customers[customer_id]
        except KeyError:
            raise CrmError(f"No customer {customer_id}") from None

    def verify(self, customer_id: str, pin: str, conversation: str) -> bool:
        ok = self.customer(customer_id).pin == pin
        self._log("verified" if ok else "verify_failed", customer_id, conversation)
        return ok

    def verified(self, customer_id: str, conversation: str) -> bool:
        return any(
            e.action == "verified"
            and e.customer == customer_id
            and e.conversation == conversation
            for e in self.audit
        )

    def change_plan(
        self, customer_id: str, plan: str, conversation: str, key: str | None = None
    ) -> int:
        """Change a customer's plan and return the change's number. A repeated
        idempotency key with the same plan returns the change it made and
        changes nothing; with another plan it is refused, because the key's
        change has been made."""
        if plan not in PLANS:
            raise CrmError(f"No plan {plan}")
        if key is not None and key in self.keys:
            made, planned = self.keys[key]
            if planned != plan:
                raise CrmError(
                    f"This request already changed the plan to {planned} "
                    f"(change {made})"
                )
            return made
        customer = self.customer(customer_id)
        before = customer.plan
        customer.plan = plan
        seq = self._log("plan_changed", customer_id, conversation, f"{before}->{plan}")
        if key is not None:
            self.keys[key] = (seq, plan)
        return seq

    def send(self, customer_id: str, message: str, conversation: str) -> None:
        self.customer(customer_id)
        self.outbox.append((customer_id, message))
        self._log("confirmation_sent", customer_id, conversation, message)

    def escalate(
        self, customer_id: str, reason: str, conversation: str, request: str = ""
    ) -> None:
        self.tickets.append((request, customer_id, reason))
        self._log("escalated", customer_id, conversation, reason, request)

    def hand_off(self, request: str, reason: str, conversation: str) -> None:
        """Queue a request for a person to follow up. A request that already
        has a ticket gets no other."""
        if any(t[0] == request for t in self.tickets):
            return
        self.tickets.append((request, "", reason))
        self._log("handed_off", "", conversation, reason, request)

    def answer(self, request: str, text: str, conversation: str) -> None:
        """Record the answer the desk gave a request."""
        self._log("answered", "", conversation, text, request)

    # What auditors and dashboards read.

    def changes(self, customer_id: str) -> int:
        return sum(
            e.action == "plan_changed" and e.customer == customer_id for e in self.audit
        )

    def changed_only_after_verification(self) -> bool:
        """Every plan change follows a verification of the same customer in the
        same conversation."""
        verified: set[tuple[str, str]] = set()
        for e in self.audit:
            if e.action == "verified":
                verified.add((e.customer, e.conversation))
            elif (
                e.action == "plan_changed"
                and (e.customer, e.conversation) not in verified
            ):
                return False
        return True

    def followed_up(self, promise: str) -> bool:
        """Every request answered with ``promise`` has a ticket."""
        ticketed = {t[0] for t in self.tickets}
        return all(
            e.request in ticketed
            for e in self.audit
            if e.action == "answered" and e.detail == promise
        )

    def confirmations_match_plans(self) -> bool:
        """Every confirmation names the plan the customer now has."""
        return all(
            self.customers[customer].plan in message.lower()
            for customer, message in self.outbox
        )
