"""Tests for shared approval enforcement."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.approval_gate import (
    ApprovalGate,
    ApprovalGateService,
    ApprovalRequiredError,
)
from shared.control_plane.approval_store import SqlAlchemyControlPlaneApprovalStore
from shared.control_plane.company_store import SqlAlchemyControlPlaneCompanyStore
from shared.control_plane.domain.approval_request import InvalidApprovalTransitionError
from shared.control_plane.models import (
    ApprovalCategory,
    ApprovalRequest,
    ApprovalStatus,
    CompanyContext,
)
from shared.core.identifiers import ApprovalRequestId, CompanyId
from tests.control_plane.test_execution_governance import _postgres_schema_factory


@pytest.mark.asyncio
async def test_approval_gate_blocks_until_approved(db_session: AsyncSession):
    companies = SqlAlchemyControlPlaneCompanyStore(db_session)
    approvals = SqlAlchemyControlPlaneApprovalStore(db_session)
    company = await companies.create_company(CompanyContext(name="Wisdoverse Cell"))
    gate = ApprovalGate(approvals)

    approval = await gate.request_approval(
        company_id=company.company_id,
        category=ApprovalCategory.TECHNICAL,
        requested_by="agent:dev-agent",
        source_agent_id="dev-agent",
        proposed_action="Run production migration",
        reason="Control-plane ledger is required",
        risk="Schema change",
        rollback_note="Run downgrade migration",
        affected_resources=["postgres"],
        artifact_links=["https://gitlab.example/mr/1"],
        trace_id="trace_approval",
    )

    with pytest.raises(ApprovalRequiredError):
        await gate.ensure_approved(approval.approval_id)

    decision = await gate.approve(approval.approval_id, resolved_by="human:cto")
    assert decision.approved is True

    allowed = await gate.ensure_approved(approval.approval_id)
    assert allowed.approved is True
    assert allowed.status == "approved"


def _session_provider(db_session: AsyncSession):
    @asynccontextmanager
    async def _provider():
        yield db_session
        await db_session.flush()

    return _provider


@pytest.mark.asyncio
async def test_approval_gate_service_requests_and_approves(db_session: AsyncSession):
    await SqlAlchemyControlPlaneCompanyStore(db_session).create_company(
        CompanyContext(company_id="cmp_test", name="Approval test")
    )
    service = ApprovalGateService(
        source_agent_id="dev-agent",
        session_provider=_session_provider(db_session),
        default_company_id="cmp_test",
        enabled=True,
        enforced=True,
    )

    approval = await service.request_approval(
        category=ApprovalCategory.TECHNICAL,
        proposed_action="Run high-risk workflow",
        reason="High risk dev task",
        risk="External workflow execution",
        rollback_note="Cancel before execution",
    )

    assert approval is not None
    assert approval.company_id == "cmp_test"
    assert approval.source_agent_id == "dev-agent"
    assert approval.affected_resources == ["agent:dev-agent"]
    with pytest.raises(ApprovalRequiredError):
        await ApprovalGate(SqlAlchemyControlPlaneApprovalStore(db_session)).ensure_approved(
            approval.approval_id
        )

    decision = await service.approve_for_sensitive_action(
        approval.approval_id,
        resolved_by="human:lead",
    )

    assert decision is not None
    assert decision.approved is True


@pytest.mark.asyncio
async def test_approval_gate_service_enforced_requires_id(db_session: AsyncSession):
    service = ApprovalGateService(
        source_agent_id="dev-agent",
        session_provider=_session_provider(db_session),
        default_company_id="cmp_test",
        enabled=True,
        enforced=True,
    )

    with pytest.raises(ApprovalRequiredError, match="control_plane_approval_required"):
        await service.approve_for_sensitive_action(None, resolved_by="human:lead")


@pytest.mark.asyncio
async def test_approval_gate_rejects(db_session: AsyncSession):
    companies = SqlAlchemyControlPlaneCompanyStore(db_session)
    approvals = SqlAlchemyControlPlaneApprovalStore(db_session)
    company = await companies.create_company(CompanyContext(name="Wisdoverse Cell"))
    gate = ApprovalGate(approvals)

    approval = await gate.request_approval(
        company_id=company.company_id,
        category=ApprovalCategory.FINANCE,
        requested_by="agent:analysis-module",
        source_agent_id="analysis-module",
        proposed_action="Increase monthly LLM budget",
        reason="Higher analysis volume",
        risk="Spend increase",
        rollback_note="Restore previous budget limit",
    )

    assert approval.affected_resources == ["agent:analysis-module"]

    decision = await gate.reject(approval.approval_id, resolved_by="human:cfo")
    assert decision.approved is False

    with pytest.raises(ApprovalRequiredError):
        await gate.ensure_approved(approval.approval_id)


@pytest.mark.asyncio
async def test_approval_gate_blocks_rejecting_approved_request(db_session: AsyncSession):
    companies = SqlAlchemyControlPlaneCompanyStore(db_session)
    approvals = SqlAlchemyControlPlaneApprovalStore(db_session)
    company = await companies.create_company(CompanyContext(name="Wisdoverse Cell"))
    gate = ApprovalGate(approvals)

    approval = await gate.request_approval(
        company_id=company.company_id,
        category=ApprovalCategory.TECHNICAL,
        requested_by="agent:dev-agent",
        source_agent_id="dev-agent",
        proposed_action="Run production migration",
        reason="Control-plane ledger is required",
        risk="Schema change",
        rollback_note="Run downgrade migration",
        affected_resources=["postgres"],
    )
    await gate.approve(approval.approval_id, resolved_by="human:cto")

    with pytest.raises(InvalidApprovalTransitionError):
        await gate.reject(approval.approval_id, resolved_by="human:cfo")


@pytest_asyncio.fixture
async def bound_approval(db_session: AsyncSession) -> ApprovalRequest:
    company = await SqlAlchemyControlPlaneCompanyStore(db_session).create_company(
        CompanyContext(name="Wisdoverse Cell")
    )
    return _bound_approval(company.company_id)


def _bound_approval(company_id: str) -> ApprovalRequest:
    return ApprovalRequest(
        company_id=company_id,
        category=ApprovalCategory.CUSTOMER,
        requested_by="agent:pjm-agent",
        source_agent_id="pjm-agent",
        proposed_action="Review the replacement plan",
        reason="The original plan failed",
        risk="Changes to delivery scope",
        rollback_note="Keep the original plan",
        affected_resources=["wp:42", "revision:1"],
        trace_id="trace_approval_retry",
        metadata={"proposal_id": "proposal_retry"},
    )


@pytest.fixture
def bound_gate(db_session: AsyncSession) -> ApprovalGateService:
    return ApprovalGateService(
        source_agent_id="pjm-agent",
        session_provider=_session_provider(db_session),
        enabled=True,
        enforced=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ApprovalStatus.APPROVED, ApprovalStatus.REJECTED])
async def test_request_approval_once_preserves_decision(
    db_session: AsyncSession,
    bound_approval: ApprovalRequest,
    bound_gate: ApprovalGateService,
    status: ApprovalStatus,
) -> None:
    store = SqlAlchemyControlPlaneApprovalStore(db_session)
    approval_id = ApprovalRequestId(bound_approval.approval_id)

    created = await bound_gate.request_approval_once(bound_approval)
    original = await store.get_approval(approval_id)
    assert created.approval_id == approval_id
    assert created.status == ApprovalStatus.PENDING
    assert original is not None
    timestamps = {"created_at", "updated_at"}
    assert original.model_dump(exclude=timestamps) == bound_approval.model_dump(
        exclude=timestamps
    )
    assert await bound_gate.request_approval_once(bound_approval) == original

    await store.resolve_approval(approval_id, status=status, resolved_by="human:lead")
    resolved = await store.get_approval(approval_id)
    replayed = await bound_gate.request_approval_once(bound_approval)
    assert replayed.status == status
    assert replayed.resolved_by == "human:lead"
    assert replayed.resolved_at is not None
    assert replayed == resolved
    assert await store.list_approvals(company_id=CompanyId(bound_approval.company_id)) == [resolved]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_agent_id", "dev-agent"),
        ("company_id", "cmp_other"),
        ("affected_resources", ["work-item:other"]),
        ("requested_by", "agent:dev-agent"),
        ("run_id", "run_other"),
        ("work_item_id", "wi_other"),
        ("goal_id", "goal_other"),
        ("trace_id", "trace_other"),
        ("proposed_action", "Review a different plan"),
        ("category", ApprovalCategory.FINANCE),
        ("risk", "Different risk"),
        ("rollback_note", "Different remedy"),
        ("reason", "Different reason"),
        ("artifact_links", ["artifact:other"]),
        ("expires_at", datetime(2030, 1, 1, tzinfo=UTC)),
        ("metadata", {"proposal_id": "proposal_other"}),
    ],
)
async def test_request_approval_once_rejects_conflicting_request(
    db_session: AsyncSession,
    bound_approval: ApprovalRequest,
    bound_gate: ApprovalGateService,
    field: str,
    value: object,
) -> None:
    store = SqlAlchemyControlPlaneApprovalStore(db_session)
    approval_id = ApprovalRequestId(bound_approval.approval_id)
    await bound_gate.request_approval_once(bound_approval)
    original = await store.get_approval(approval_id)

    with pytest.raises(ApprovalRequiredError):
        await bound_gate.request_approval_once(
            bound_approval.model_copy(update={field: value})
        )

    assert original is not None
    assert await store.get_approval(approval_id) == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_agent_id", "dev-agent"),
        ("requested_by", "human:lead"),
        ("status", ApprovalStatus.APPROVED),
        ("resolved_by", "human:lead"),
        ("resolved_at", datetime(2026, 1, 1, tzinfo=UTC)),
    ],
)
async def test_request_approval_once_rejects_invalid_initial_state(
    db_session: AsyncSession,
    bound_approval: ApprovalRequest,
    bound_gate: ApprovalGateService,
    field: str,
    value: ApprovalStatus | str | datetime,
) -> None:
    with pytest.raises(ApprovalRequiredError):
        await bound_gate.request_approval_once(
            bound_approval.model_copy(update={field: value})
        )

    store = SqlAlchemyControlPlaneApprovalStore(db_session)
    assert await store.get_approval(ApprovalRequestId(bound_approval.approval_id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("second_value", [True, 1], ids=["same-intent", "conflict"])
async def test_postgres_concurrent_approval_requests_share_one_receipt(
    monkeypatch: pytest.MonkeyPatch, second_value: bool | int
) -> None:
    barrier = asyncio.Barrier(2)
    get_approval = SqlAlchemyControlPlaneApprovalStore.get_approval

    async def read_together(
        store: SqlAlchemyControlPlaneApprovalStore, approval_id: ApprovalRequestId
    ) -> ApprovalRequest | None:
        receipt = await get_approval(store, approval_id)
        if receipt is None:
            await asyncio.wait_for(barrier.wait(), timeout=10)
        return receipt

    monkeypatch.setattr(SqlAlchemyControlPlaneApprovalStore, "get_approval", read_together)
    async with _postgres_schema_factory("test_approval_race") as factory:
        async with factory.begin() as session:
            company = await SqlAlchemyControlPlaneCompanyStore(session).create_company(
                CompanyContext(name="Wisdoverse Cell")
            )
        approval = _bound_approval(company.company_id)
        requests = [
            approval.model_copy(update={"metadata": {**approval.metadata, "replacement": value}})
            for value in (True, second_value)
        ]
        gate = ApprovalGateService(
            source_agent_id=approval.source_agent_id, session_provider=factory.begin, enabled=True
        )
        async with asyncio.timeout(20):
            results = await asyncio.gather(
                *(gate.request_approval_once(request) for request in requests), return_exceptions=True
            )
        async with factory() as session:
            store = SqlAlchemyControlPlaneApprovalStore(session)
            (stored,) = await store.list_approvals(company_id=CompanyId(company.company_id))

    receipt_json = stored.model_dump_json()
    assert receipt_json in [request.model_dump_json() for request in requests]
    for request, result in zip(requests, results, strict=True):
        if request.model_dump_json() == receipt_json:
            assert isinstance(result, ApprovalRequest)
            assert result.model_dump_json() == receipt_json
        else:
            assert isinstance(result, ApprovalRequiredError)
            assert str(result) == "approval_request_conflict"
