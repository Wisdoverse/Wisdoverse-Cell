"""Control Plane domain-event outbox mapping."""

from __future__ import annotations

from typing import Any

from shared.schemas.event import Event, EventMetadata, EventTypes
from shared.schemas.event_payloads import validate_event_payload

from .domain.audit_event import clean_audit_detail
from .domain.budget_policy import BudgetPolicyUpdated
from .domain.budget_usage import BudgetUsageRecorded
from .domain_event_audit import BudgetDomainAudit, _audit_target_for
from .models import AuditEvent

CONTROL_PLANE_EVENT_SOURCE_AGENT = "control-plane"
_BUDGET_EVENT_TYPES = frozenset(
    {
        EventTypes.BUDGET_POLICY_CREATED,
        EventTypes.BUDGET_POLICY_UPDATED,
        EventTypes.BUDGET_USAGE_RECORDED,
    }
)


def audit_event_carries_domain_event(event: AuditEvent) -> bool:
    """Check whether an audit record is a domain-event staging candidate."""
    if isinstance(event, BudgetDomainAudit):
        return True
    return event.action not in _BUDGET_EVENT_TYPES and bool(event.detail.get("domain_event"))


def outbox_event_from_audit_event(event: AuditEvent) -> Event:
    """Build an integration event during domain-event audit append."""
    payload: dict[str, Any] = {
        "audit_event_id": event.audit_event_id,
        "company_id": event.company_id,
        "target_type": event.target_type,
        "target_id": event.target_id,
        "actor_type": event.actor_type,
        "actor_id": event.actor_id,
    }
    if event.run_id:
        payload["run_id"] = event.run_id
    if event.work_item_id:
        payload["work_item_id"] = event.work_item_id

    if event.action in _BUDGET_EVENT_TYPES or isinstance(event, BudgetDomainAudit):
        payload.update(_budget_outbox_fields(event))
        validate_event_payload(event.action, payload)
    else:
        detail = clean_audit_detail(event.detail)
        payload.update(domain_event=detail.get("domain_event", event.action), detail=detail)

    return Event(
        event_type=event.action,
        timestamp=event.created_at,
        source_agent=CONTROL_PLANE_EVENT_SOURCE_AGENT,
        payload=payload,
        schema_version="1.0",
        metadata=EventMetadata(
            trace_id=event.trace_id,
            correlation_id=event.audit_event_id,
        ),
    )


def _budget_outbox_fields(event: AuditEvent) -> dict[str, Any]:
    if not isinstance(event, BudgetDomainAudit):
        raise ValueError("budget outbox staging requires a budget domain event")

    domain_event = event.budget_event
    target = _audit_target_for(domain_event)
    if (
        event.action != target.action
        or event.target_type != target.target_type
        or event.target_id != target.target_id
        or event.company_id != domain_event.company_id
    ):
        raise ValueError("budget domain event does not match its audit record")

    detail: dict[str, Any] = {
        "company_id": event.company_id,
        "budget_id": domain_event.budget_id,
        "domain_event": domain_event.event_name,
    }
    if isinstance(domain_event, BudgetUsageRecorded):
        fields: dict[str, Any] = {
            "usage_id": domain_event.usage_id,
            "model": domain_event.model,
            "cost_usd": domain_event.cost_usd,
            "input_tokens": domain_event.input_tokens,
            "output_tokens": domain_event.output_tokens,
        }
        detail.update(fields, run_id=event.run_id, trace_id=event.trace_id)
    else:
        scope = {
            "scope": domain_event.scope,
            "scope_id": domain_event.scope_id,
            "period": domain_event.period,
        }
        snapshot = {
            "limit_usd": domain_event.limit_usd,
            "warning_threshold": domain_event.warning_threshold,
            "model_allowlist": list(domain_event.model_allowlist),
        }
        detail.update(scope)
        if isinstance(domain_event, BudgetPolicyUpdated):
            status = domain_event.to_status.value
            detail.update(
                from_status=domain_event.from_status.value,
                to_status=status,
                changed_fields=list(domain_event.changed_fields),
            )
        else:
            status = domain_event.status.value
            detail.update(snapshot, status=status)
        fields = {**scope, **snapshot, "status": status}

    return {
        **fields,
        "budget_id": domain_event.budget_id,
        "domain_event": domain_event.event_name,
        "trace_id": event.trace_id,
        "detail": detail,
    }


__all__ = [
    "CONTROL_PLANE_EVENT_SOURCE_AGENT",
    "audit_event_carries_domain_event",
    "outbox_event_from_audit_event",
]
