"""Structured error hierarchy. Every error carries a stable `code`."""

from __future__ import annotations


class SkillFlowError(Exception):
    code = "skillflow_error"

    def __init__(self, message: str, **details: object) -> None:
        super().__init__(message)
        self.details = details

    def to_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": str(self), "details": self.details}


class SkillInvalid(SkillFlowError):
    code = "skill_invalid"


class SkillIntegrityError(SkillFlowError):
    code = "skill_integrity"


class SkillConflict(SkillFlowError):
    code = "skill_conflict"


class DependencyError(SkillFlowError):
    code = "dependency"


class ContractInvalid(SkillFlowError):
    code = "contract_invalid"


class PolicyDenied(SkillFlowError):
    code = "policy_denied"


class ApprovalRequired(SkillFlowError):
    code = "approval_required"


class BudgetExceeded(SkillFlowError):
    code = "context_budget_exceeded"


class ToolError(SkillFlowError):
    """The tool answered with an error. Permanent unless it is a TransientToolError."""

    code = "tool_error"


class TransientToolError(ToolError):
    code = "tool_transient"


class ToolTimeout(TransientToolError):
    """No answer in time, so the outcome of a side effect is UNKNOWN."""

    code = "tool_timeout"


class InvalidToolResponse(ToolError):
    code = "tool_invalid_response"


class IndeterminateEffect(SkillFlowError):
    """A side effect may or may not have happened and the tool contract gives no way to find out."""

    code = "indeterminate_effect"


class GateFailed(SkillFlowError):
    """Verification failed before an irreversible step, so the step was not released."""

    code = "gate_failed"


class LeaseHeld(SkillFlowError):
    code = "lease_held"


class RunCancelled(SkillFlowError):
    code = "cancelled"
