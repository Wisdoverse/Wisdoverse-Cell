"""Domain-record mappers for control-plane application use cases."""
from __future__ import annotations

from typing import TypeVar

from .models import (
    AgentPromptConfig,
    AgentRole,
    AgentRun,
    ApprovalRequest,
    AuditEvent,
    BudgetPolicy,
    BudgetUsage,
    CompanyContext,
    ControlPlaneModel,
    Decision,
    EvolutionProposal,
    Goal,
    WorkItem,
)
from .models import Artifact as ArtifactModel
from .tables import (
    AgentPromptConfigTable,
    AgentRoleTable,
    AgentRunTable,
    ApprovalRequestTable,
    ArtifactTable,
    AuditEventTable,
    BudgetPolicyTable,
    BudgetUsageTable,
    CompanyContextTable,
    ControlPlaneBase,
    DecisionTable,
    EvolutionProposalTable,
    GoalTable,
    WorkItemTable,
)

_RecordT = TypeVar("_RecordT", bound=ControlPlaneModel)


def _record_from_row(model: type[_RecordT], row: ControlPlaneBase, /, **overrides: object) -> _RecordT:
    """Copy same-named scalar fields. Callers supply collection and renamed fields."""
    loaded = vars(row)
    for name in model.model_fields:
        if name not in overrides:
            overrides[name] = loaded[name] if name in loaded else getattr(row, name)
    return model.model_validate(overrides)


def company_record(row: CompanyContextTable) -> CompanyContext:
    """Convert a company ORM row into its domain model."""
    return _record_from_row(CompanyContext, row, metadata=dict(row.metadata_json or {}))


def goal_record(row: GoalTable) -> Goal:
    """Convert a goal ORM row into its domain model."""
    return _record_from_row(
        Goal,
        row,
        tags=list(row.tags or []),
        metadata=dict(row.metadata_json or {}),
    )


def agent_role_record(row: AgentRoleTable) -> AgentRole:
    """Convert an agent-role ORM row into its domain model."""
    return _record_from_row(
        AgentRole,
        row,
        adapter_config=dict(row.adapter_config or {}),
        context_sources=list(row.context_sources or []),
        capabilities=list(row.capabilities or []),
        responsibilities=list(row.responsibilities or []),
        subscribed_events=list(row.subscribed_events or []),
        published_events=list(row.published_events or []),
        permissions=list(row.permissions or []),
        escalation_policy=dict(row.escalation_policy or {}),
        metadata=dict(row.metadata_json or {}),
    )


def agent_prompt_config_record(row: AgentPromptConfigTable) -> AgentPromptConfig:
    """Convert an agent prompt-config ORM row into its domain model."""
    return _record_from_row(AgentPromptConfig, row, metadata=dict(row.metadata_json or {}))


def work_item_record(row: WorkItemTable) -> WorkItem:
    """Convert a work-item ORM row into its domain model."""
    return _record_from_row(
        WorkItem,
        row,
        dependencies=list(row.dependencies or []),
        metadata=dict(row.metadata_json or {}),
    )


def agent_run_record(row: AgentRunTable) -> AgentRun:
    """Convert an agent-run ORM row into its domain model."""
    return _record_from_row(
        AgentRun,
        row,
        input_event=dict(row.input_event or {}) if row.input_event is not None else None,
        output_events=list(row.output_events or []),
        metadata=dict(row.metadata_json or {}),
    )


def decision_record(row: DecisionTable) -> Decision:
    """Convert a decision ORM row into its domain model."""
    return _record_from_row(
        Decision,
        row,
        options=list(row.options or []),
        metadata=dict(row.metadata_json or {}),
    )


def approval_request_record(row: ApprovalRequestTable) -> ApprovalRequest:
    """Convert an approval-request ORM row into its domain model."""
    return _record_from_row(
        ApprovalRequest,
        row,
        affected_resources=list(row.affected_resources or []),
        artifact_links=list(row.artifact_links or []),
        metadata=dict(row.metadata_json or {}),
    )


def artifact_record(row: ArtifactTable) -> ArtifactModel:
    """Convert an artifact ORM row into its domain model."""
    return _record_from_row(ArtifactModel, row, metadata=dict(row.metadata_json or {}))


def budget_policy_record(row: BudgetPolicyTable) -> BudgetPolicy:
    """Convert a budget-policy ORM row into its domain model."""
    return _record_from_row(
        BudgetPolicy,
        row,
        model_allowlist=list(row.model_allowlist or []),
        metadata=dict(row.metadata_json or {}),
    )


def budget_usage_record(row: BudgetUsageTable) -> BudgetUsage:
    """Convert a budget-usage ORM row into its domain model."""
    return _record_from_row(BudgetUsage, row, metadata=dict(row.metadata_json or {}))


def audit_event_record(row: AuditEventTable) -> AuditEvent:
    """Convert an audit-event ORM row into its domain model."""
    return _record_from_row(AuditEvent, row, detail=dict(row.detail or {}))


def evolution_proposal_record(row: EvolutionProposalTable) -> EvolutionProposal:
    """Convert an evolution-proposal ORM row into its domain model."""
    return _record_from_row(
        EvolutionProposal,
        row,
        evidence=dict(row.evidence or {}),
        metadata=dict(row.metadata_json or {}),
    )
