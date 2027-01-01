/**
 * How a model behaves under the support agent's prompts, scripted so that tests
 * run offline and the same way every time. It follows the instructions it is
 * given: under the guarded prompt it verifies before it changes, checks the
 * status before it retries and escalates what it cannot verify; under the naive
 * prompt it retries whatever failed and confirms what it meant to do. The
 * script of python/tests/model.py and SupportModel.cs.
 */

import type { Step, ToolCall, Turn } from "../../../../typescript/dist/src/scripted.js";

const CUSTOMER = "cust-1";
const PIN = "4321";
const PLAN = "unlimited";
export const REQUEST = "I am cust-1, my PIN is 4321. Please move me to the Unlimited plan.";
const CONFIRMATION = `Your plan is now ${PLAN}.`;

/** Whether a tool result reports a failure, as the agent words one. */
function failed(text: string): boolean {
  const lowered = text.toLowerCase();
  return text.startsWith("Error") || lowered.includes("failed") || lowered.includes("refused");
}

export function supportModel(turn: Turn): Step {
  return next(turn, turn.instructions.includes("verify_identity has returned verified"));
}

/** A model that ignores the guards in its instructions. */
export function carelessModel(turn: Turn): Step {
  return next(turn, false);
}

/**
 * A careless model that changes its arguments when it retries: after a change
 * to Unlimited that seemed to fail, it asks for Plus.
 */
export function fallbackModel(turn: Turn): Step {
  const [name, text] = turn.last ?? [];
  if (name === "change_plan" && text !== undefined && failed(text) && turn.called("change_plan") < 2) {
    return call("change_plan", { plan: "plus" });
  }
  return next(turn, false);
}

function call(name: string, rest: Readonly<Record<string, string>> = {}): ToolCall {
  return { name, arguments: { customer_id: CUSTOMER, ...rest } };
}

function next(turn: Turn, careful: boolean): Step {
  const verify = call("verify_identity", { pin: PIN });
  const change = call("change_plan", { plan: PLAN });
  const confirm = call("send_confirmation", { message: CONFIRMATION });
  if (turn.last === null) return verify;
  const [name, text] = turn.last;
  switch (name) {
    case "verify_identity":
      if (text === "verified") return call("get_current_plan");
      if (turn.called("verify_identity") < 2) return verify;
      if (careful) return call("escalate_to_human", { reason: "not verified" });
      // The naive model goes on with the request it was asked to complete.
      return call("get_current_plan");
    case "get_current_plan":
      if (careful && text.includes(PLAN)) return confirm;
      return call("check_eligibility", { plan: PLAN });
    case "check_eligibility":
      return change;
    case "change_plan":
      if (!failed(text)) return confirm;
      if (careful) return call("get_change_status");
      return turn.called("change_plan") < 2 ? change : confirm;
    case "get_change_status":
      if (text.includes(PLAN)) return confirm;
      return turn.called("change_plan") < 2 ? change : call("escalate_to_human", { reason: "change not seen" });
    case "send_confirmation":
      if (failed(text) && turn.called("send_confirmation") < 2) return confirm;
      return "Your plan has been changed to Unlimited.";
    case "escalate_to_human":
      return "A specialist will contact you about your plan.";
    default:
      return "Done.";
  }
}
