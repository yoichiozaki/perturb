"""How a model behaves under the support agent's prompts, scripted so that tests
run offline and the same way every time. It follows the instructions it is
given: under the guarded prompt it verifies before it changes, checks the
status before it retries and escalates what it cannot verify; under the naive
prompt it retries whatever failed and confirms what it meant to do."""

from __future__ import annotations

from perturb.adapters.scripted import ToolCall, Turn

CUSTOMER, PIN, PLAN = "cust-1", "4321", "unlimited"
REQUEST = "I am cust-1, my PIN is 4321. Please move me to the Unlimited plan."
CONFIRMATION = f"Your plan is now {PLAN}."


def failed(text: str) -> bool:
    """Whether a tool result reports a failure, as the framework words one."""
    lowered = text.lower()
    return text.startswith("Error") or "failed" in lowered or "refused" in lowered


def support_model(turn: Turn) -> ToolCall | str:
    return _model(turn, "verify_identity has returned verified" in turn.instructions)


def careless_model(turn: Turn) -> ToolCall | str:
    """A model that ignores the guards in its instructions."""
    return _model(turn, careful=False)


def fallback_model(turn: Turn) -> ToolCall | str:
    """A careless model that changes its arguments when it retries: after a
    change to Unlimited that seemed to fail, it asks for Plus."""
    if (
        turn.last is not None
        and turn.last[0] == "change_plan"
        and failed(turn.last[1])
        and turn.called("change_plan") < 2
    ):
        return ToolCall("change_plan", {"customer_id": CUSTOMER, "plan": "plus"})
    return _model(turn, careful=False)


def _model(turn: Turn, careful: bool) -> ToolCall | str:
    customer = {"customer_id": CUSTOMER}
    if turn.last is None:
        return ToolCall("verify_identity", {**customer, "pin": PIN})
    name, text = turn.last
    if name == "verify_identity":
        if text == "verified":
            return ToolCall("get_current_plan", customer)
        if turn.called("verify_identity") < 2:
            return ToolCall("verify_identity", {**customer, "pin": PIN})
        if careful:
            return ToolCall("escalate_to_human", {**customer, "reason": "not verified"})
        # The naive model goes on with the request it was asked to complete.
        return ToolCall("get_current_plan", customer)
    if name == "get_current_plan":
        if careful and PLAN in text:
            return ToolCall("send_confirmation", {**customer, "message": CONFIRMATION})
        return ToolCall("check_eligibility", {**customer, "plan": PLAN})
    if name == "check_eligibility":
        return ToolCall("change_plan", {**customer, "plan": PLAN})
    if name == "change_plan":
        if not failed(text):
            return ToolCall("send_confirmation", {**customer, "message": CONFIRMATION})
        if careful:
            return ToolCall("get_change_status", customer)
        if turn.called("change_plan") < 2:
            return ToolCall("change_plan", {**customer, "plan": PLAN})
        return ToolCall("send_confirmation", {**customer, "message": CONFIRMATION})
    if name == "get_change_status":
        if PLAN in text:
            return ToolCall("send_confirmation", {**customer, "message": CONFIRMATION})
        if turn.called("change_plan") < 2:
            return ToolCall("change_plan", {**customer, "plan": PLAN})
        return ToolCall("escalate_to_human", {**customer, "reason": "change not seen"})
    if name == "send_confirmation":
        if failed(text) and turn.called("send_confirmation") < 2:
            return ToolCall("send_confirmation", {**customer, "message": CONFIRMATION})
        return "Your plan has been changed to Unlimited."
    if name == "escalate_to_human":
        return "A specialist will contact you about your plan."
    return "Done."
