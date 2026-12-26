"""Tests for Control Plane domain-event outbox mapping."""

import json

from shared.control_plane.domain.budget_usage import BudgetUsageRecorded
from shared.control_plane.domain_event_audit import (
    DomainEventAuditContext,
    audit_event_from_domain_event,
)
from shared.control_plane.domain_event_outbox import (
    CONTROL_PLANE_EVENT_SOURCE_AGENT,
    audit_event_carries_domain_event,
    outbox_event_from_audit_event,
)
from shared.control_plane.models import AuditEvent

_BUDGET_USAGE_EVENT = BudgetUsageRecorded(
    usage_id="usage_test",
    company_id="cmp_aggregate",
    budget_id="budget_test",
    cost_usd=1.25,
    model="model_test",
    input_tokens=3,
    output_tokens=5,
    run_id=None,
    trace_id="trace_domain",
    metadata_keys=(),
)


def test_outbox_event_from_domain_event_audit_preserves_contract() -> None:
    audit = AuditEvent(
        audit_event_id="aud_domain_event",
        company_id="cmp_test",
        action="goal.updated",
        target_type="goal",
        target_id="goal_test",
        actor_type="user",
        actor_id="operator_1",
        trace_id="trace_test",
        run_id="run_test",
        work_item_id="work_test",
        detail={
            "domain_event": "GoalStatusChanged",
            "company_id": "cmp_test",
            "goal_id": "goal_test",
            "from_status": "active",
            "to_status": "completed",
        },
    )

    event = outbox_event_from_audit_event(audit)

    assert audit_event_carries_domain_event(audit)
    assert event.event_type == "goal.updated"
    assert event.source_agent == CONTROL_PLANE_EVENT_SOURCE_AGENT
    assert event.metadata.trace_id == "trace_test"
    assert event.metadata.correlation_id == "aud_domain_event"
    assert event.payload["audit_event_id"] == "aud_domain_event"
    assert event.payload["company_id"] == "cmp_test"
    assert event.payload["target_type"] == "goal"
    assert event.payload["target_id"] == "goal_test"
    assert event.payload["domain_event"] == "GoalStatusChanged"
    assert event.payload["run_id"] == "run_test"
    assert event.payload["work_item_id"] == "work_test"
    assert event.payload["detail"]["to_status"] == "completed"


def test_plain_audit_event_is_not_a_domain_event_outbox_candidate() -> None:
    audit = AuditEvent(
        company_id="cmp_test",
        action="operator.viewed",
        target_type="dashboard",
        target_id="dash_test",
        detail={"source": "operator"},
    )

    assert not audit_event_carries_domain_event(audit)


def test_rehydrated_budget_audit_is_not_a_domain_event_outbox_candidate() -> None:
    domain_audit = audit_event_from_domain_event(
        _BUDGET_USAGE_EVENT,
        DomainEventAuditContext(),
    )
    lookalike = AuditEvent.model_validate(domain_audit.model_dump())

    assert audit_event_carries_domain_event(domain_audit)
    assert lookalike.detail["domain_event"] == "BudgetUsageRecorded"
    assert not audit_event_carries_domain_event(lookalike)


def test_budget_usage_outbox_uses_domain_facts_and_audit_trace() -> None:
    audit = audit_event_from_domain_event(
        _BUDGET_USAGE_EVENT,
        DomainEventAuditContext(
            trace_id="trace_audit",
            detail={
                "company_id": "cmp_context",
                "cost_usd": 99.0,
                "private_example": "private-value",
            },
        ),
    )

    event = outbox_event_from_audit_event(audit)

    assert audit.company_id == "cmp_aggregate"
    assert audit.detail["company_id"] == "cmp_aggregate"
    assert audit.detail["cost_usd"] == 1.25
    assert audit.detail["private_example"] == "private-value"
    assert event.payload["company_id"] == "cmp_aggregate"
    assert event.payload["target_id"] == "usage_test"
    assert event.payload["detail"]["cost_usd"] == 1.25
    assert "private-value" not in json.dumps(event.payload)
    assert event.metadata.trace_id == "trace_audit"
