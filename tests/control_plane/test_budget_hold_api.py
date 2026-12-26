"""Contract tests for operator budget hold recovery."""

import hashlib
import json
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException

from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.budget_guard import BudgetGuard
from shared.control_plane.budget_guard_store import SqlAlchemyControlPlaneBudgetGuardStore
from shared.control_plane.models import BudgetPeriod, BudgetPolicy, BudgetScope, CompanyContext
from shared.control_plane.store_factory import ControlPlaneStores
from shared.middleware.error_handler import http_exception_handler, validation_exception_handler
from shared.schemas.event import EventTypes

API = "/api/v1/control-plane"
HOLDS = f"{API}/budgets/holds"
COMPANY = "cmp_hold_api"
FOREIGN = "cmp_hold_api_foreign"
ATTEMPT = "b" * 32
RECONCILE = f"{HOLDS}/{ATTEMPT}/reconcile"
MODEL = "test-budget-model"
TRACE = "trace-hold-api"
READ_SCOPE = "control-plane:read"
WRITE_SCOPE = "budget:write"
RELEASE = {
    "company_id": COMPANY,
    "action": "release",
    "reason": "Verified provider receipt",
    "evidence_ref": "receipt:synthetic-hold",
    "dispatcher_stopped": True,
}


def _token(actor: str) -> dict[str, str]:
    return {"X-Control-Plane-Operator-Token": f"synthetic-hold-{actor}"}


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    grants = [
        {
            "actor_id": actor,
            "token_sha256": hashlib.sha256(f"synthetic-hold-{actor}".encode()).hexdigest(),
            "companies": companies,
            "scopes": scopes,
        }
        for actor, companies, scopes in (
            ("operator", [COMPANY], [READ_SCOPE, WRITE_SCOPE]),
            ("board", [COMPANY, FOREIGN], [READ_SCOPE, WRITE_SCOPE]),
            ("reader", [COMPANY], [READ_SCOPE]),
            ("writer", [COMPANY], [WRITE_SCOPE]),
        )
    ]
    monkeypatch.setattr(settings, "control_plane_company_id", COMPANY)
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps(grants))
    app = FastAPI()
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.include_router(create_control_plane_router(session_provider=async_sessionmaker(
        bind=db_session.bind, expire_on_commit=False,
    )))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=_token("operator"),
    ) as api_client:
        yield api_client


@pytest_asyncio.fixture
async def hold_guard(db_session: AsyncSession) -> BudgetGuard:
    stores = ControlPlaneStores(db_session)
    for company_id in (COMPANY, FOREIGN):
        await stores.companies.create_company(CompanyContext(company_id=company_id, name=company_id))
        await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.DAILY,
                limit_usd=10,
            )
        )
    await db_session.commit()
    return BudgetGuard(SqlAlchemyControlPlaneBudgetGuardStore(db_session))


async def _reserve(guard: BudgetGuard, attempt_id: str, company_id: str = COMPANY) -> None:
    hold = await guard.reserve(
        attempt_id=attempt_id,
        company_id=company_id,
        source_agent_id="test-agent",
        scope=BudgetScope.COMPANY,
        period=BudgetPeriod.DAILY,
        estimated_cost_usd=1,
        model=MODEL,
        trace_id=TRACE,
    )
    assert hold is not None


@pytest.mark.asyncio
async def test_budget_hold_list_is_available(client: AsyncClient) -> None:
    response = await client.get(HOLDS, params={"company_id": COMPANY}, headers=_token("reader"))
    assert response.status_code == 200
    assert response.json() == {"items": []}

    missing = await client.post(RECONCILE, json=RELEASE)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "budget_hold_not_found"


@pytest.mark.asyncio
async def test_budget_hold_list_is_company_scoped_and_bounded(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
) -> None:
    newer_attempt, foreign_attempt = "a" * 32, "c" * 32
    await _reserve(hold_guard, ATTEMPT)
    await _reserve(hold_guard, newer_attempt)
    await _reserve(hold_guard, foreign_attempt, FOREIGN)
    await db_session.commit()

    for limit, expected in ((1, [ATTEMPT]), (100, [ATTEMPT, newer_attempt])):
        response = await client.get(HOLDS, params={"company_id": COMPANY, "limit": limit})
        assert response.status_code == 200
        items = response.json()["items"]
        assert [item["attempt_id"] for item in items] == expected
        assert all(item["state"] == "open" and "evidence_ref" not in item for item in items)

    for limit in (0, 101):
        response = await client.get(HOLDS, params={"company_id": COMPANY, "limit": limit})
        assert response.status_code == 422


@pytest.mark.asyncio
async def test_budget_hold_routes_enforce_scope_and_company_selectors(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
) -> None:
    await _reserve(hold_guard, ATTEMPT, FOREIGN)
    await db_session.commit()

    denied = (
        await client.get(HOLDS, params={"company_id": FOREIGN}),
        await client.get(HOLDS, params={"company_id": COMPANY}, headers=_token("writer")),
        await client.post(RECONCILE, json=RELEASE, headers=_token("reader")),
        await client.post(RECONCILE, json=RELEASE | {"company_id": FOREIGN}),
        await client.post(
            RECONCILE, params={"company_id": COMPANY}, json=RELEASE | {"company_id": FOREIGN},
        ),
    )
    for response in denied:
        assert response.status_code == 403
        assert response.json()["detail"] == "operator_scope_denied"

    conflict = await client.post(
        RECONCILE, params={"company_id": COMPANY}, json=RELEASE | {"company_id": FOREIGN},
        headers=_token("board"),
    )
    assert conflict.status_code == 422

    missing = await client.post(RECONCILE, json=RELEASE)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "budget_hold_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"evidence_ref": None}, id="missing-evidence"),
        pytest.param({"evidence_ref": " "}, id="blank-evidence"),
        pytest.param({"reason": " "}, id="blank-reason"),
        pytest.param({"company_id": None}, id="missing-company"),
        pytest.param({"operator_id": "forged"}, id="spoofed-operator"),
        pytest.param({"actor_id": "forged"}, id="spoofed-actor"),
        pytest.param({"dispatcher_stopped": None}, id="missing-dispatcher"),
        pytest.param({"dispatcher_stopped": False}, id="running-dispatcher"),
        pytest.param({"dispatcher_stopped": 1}, id="numeric-dispatcher"),
        pytest.param({"dispatcher_stopped": "true"}, id="string-dispatcher"),
        pytest.param({"action": "charge"}, id="missing-cost"),
        pytest.param({"action": "charge", "cost_usd": True}, id="boolean-cost"),
        pytest.param({"action": "charge", "cost_usd": -0.5}, id="negative-cost"),
        pytest.param({"action": "charge", "cost_usd": "1e309"}, id="nonfinite-cost"),
        pytest.param({"action": "charge", "cost_usd": 0.1, "input_tokens": -1}, id="negative-tokens"),
        pytest.param({"cost_usd": 0}, id="release-with-cost"),
        pytest.param({"input_tokens": 0}, id="release-with-tokens"),
    ],
)
async def test_budget_hold_reconcile_rejects_malformed_requests(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
    change: dict[str, object],
) -> None:
    await _reserve(hold_guard, ATTEMPT)
    await db_session.commit()
    body = {key: value for key, value in (RELEASE | change).items() if value is not None}
    # An unquoted JSON exponent exercises a non-finite numeric input.
    response = await client.post(
        RECONCILE,
        content=json.dumps(body).replace('"1e309"', "1e309"),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422

    opened = await client.get(HOLDS, params={"company_id": COMPANY})
    assert opened.status_code == 200
    assert [item["attempt_id"] for item in opened.json()["items"]] == [ATTEMPT]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "cost"),
    [("release", None), ("charge", 0.25), ("charge", 0.0)],
    ids=["release", "charge", "verified-zero-charge"],
)
async def test_budget_hold_recovery_replays_and_audits(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
    action: str, cost: float | None,
) -> None:
    await _reserve(hold_guard, ATTEMPT)
    await db_session.commit()
    body = RELEASE | {"action": action}
    if cost is not None:
        body.update(cost_usd=cost, input_tokens=3, output_tokens=5)

    result = await client.post(RECONCILE, json=body)
    assert result.status_code == 200
    result_body = result.json()
    usage_id = result_body["usage_id"]
    assert result_body == {
        "attempt_id": ATTEMPT,
        "state": "released" if cost is None else "charged",
        "usage_id": usage_id,
    }

    replay = await client.post(RECONCILE, json=body)
    assert replay.status_code == 200
    assert replay.json() == result_body
    for changes in ({"evidence_ref": "receipt:different"}, {"reason": "Changed verification"}):
        conflict = await client.post(RECONCILE, json=body | changes)
        assert conflict.status_code == 409
    other_action = RELEASE if cost is not None else RELEASE | {"action": "charge", "cost_usd": 0}
    assert (await client.post(RECONCILE, json=other_action)).status_code == 409
    actor_conflict = await client.post(RECONCILE, json=body, headers=_token("board"))
    assert actor_conflict.status_code == 409

    opened = await client.get(HOLDS, params={"company_id": COMPANY})
    assert opened.status_code == 200
    assert opened.json() == {"items": []}

    usage = await client.get(f"{API}/budgets/usage", params={"company_id": COMPANY})
    assert usage.status_code == 200
    if cost is None:
        assert usage_id is None
        assert usage.json()["usage"] == []
    else:
        assert usage_id
        (charge,) = usage.json()["usage"]
        assert (charge["usage_id"], charge["cost_usd"], charge["model"]) == (usage_id, cost, MODEL)
        assert (charge["input_tokens"], charge["output_tokens"], charge["trace_id"]) == (3, 5, TRACE)

    audit = await client.get(f"{API}/audit-events", params={"company_id": COMPANY})
    assert audit.status_code == 200
    audits = audit.json()["audit_events"]
    (recovery,) = [row for row in audits if row["action"] == "budget_hold.reconciled"]
    assert (recovery["target_type"], recovery["target_id"]) == ("budget_hold", ATTEMPT)
    assert recovery["actor_id"] == "operator"
    assert recovery["detail"]["action"] == action
    assert recovery["detail"]["reason"] == body["reason"]
    assert recovery["detail"]["evidence_ref"] == body["evidence_ref"]
    assert [
        row["target_id"] for row in audits if row["action"] == EventTypes.BUDGET_USAGE_RECORDED
    ] == ([] if cost is None else [usage_id])
