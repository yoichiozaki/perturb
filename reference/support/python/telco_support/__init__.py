"""A telecom support agent and its CRM. No dependency on Perturb."""

from .agent import Policy, create_support_agent, handle
from .crm import Crm, CrmError

__all__ = ["Crm", "CrmError", "Policy", "create_support_agent", "handle"]
