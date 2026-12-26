"""Contract tests for operator budget hold recovery."""

import hashlib
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException
from structlog.testing import capture_logs

from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.budget_guard import BudgetGuard
from shared.control_plane.budget_guard_store import SqlAlchemyControlPlaneBudgetGuardStore
from shared.control_plane.models import BudgetPeriod, BudgetPolicy, BudgetScope, CompanyContext
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import BudgetHoldTable, BudgetUsageTable, control_plane_metadata
from shared.infra.event_publisher import EventBusEventPublisher
from shared.middleware.error_handler import http_exception_handler, validation_exception_handler
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import BudgetUsageRecordedPayload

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
async def db_session(tmp_path: Path) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(control_plane_metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    await engine.dispose()


@pytest.fixture
def direct_events(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> Iterator[list[tuple[Event, str | None]]]:
    observations: list[tuple[Event, str | None]] = []
    observer_fails = getattr(request, "param", False)

    async def record(self: EventBusEventPublisher, event: Event) -> bool:
        usage_id = event.payload.get("usage_id")
        # A separate connection cannot see an uncommitted charge.
        async with AsyncSession(db_session.bind) as observer:
            usage = await observer.get(BudgetUsageTable, usage_id) if isinstance(usage_id, str) else None
        observations.append((event, usage.budget_id if usage is not None else None))
        if observer_fails:
            raise RuntimeError("Synthetic event observer failure: synthetic-private-diagnostic")
        return True

    monkeypatch.setattr(EventBusEventPublisher, "publish", record)
    with capture_logs() as logs:
        yield observations
    if observer_fails:
        (failure,) = [log for log in logs if log.get("event") == "budget_usage_event_publish_failed"]
        assert failure["error_type"] == "RuntimeError"
        assert "synthetic-private-diagnostic" not in repr(failure)


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, direct_events: list,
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
    assert response.json() == {"items": [], "next_cursor": None}

    missing = await client.post(RECONCILE, json=RELEASE)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "budget_hold_not_found"


@pytest.mark.asyncio
async def test_budget_hold_reconcile_openapi_usage_rules(client: AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    openapi = response.json()
    operation = openapi["paths"][f"{HOLDS}/{{attempt_id}}/reconcile"]["post"]
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    validator = Draft202012Validator({"components": openapi["components"], **schema})

    costs = {
        "absent": {},
        "zero": {"cost_usd": 0},
        "positive": {"cost_usd": 0.25},
        "null": {"cost_usd": None},
    }
    token_cases = (
        {}, {"input_tokens": 0}, {"output_tokens": 0}, {"input_tokens": 0, "output_tokens": 0},
    )
    accepted = set()
    for action, (cost, cost_fields), tokens in product(
        ("release", "charge"), costs.items(), token_cases,
    ):
        if validator.is_valid(RELEASE | {"action": action} | cost_fields | tokens):
            accepted.add((action, cost, tuple(tokens)))

    assert accepted == {("release", "absent", ())} | {
        ("charge", cost, tuple(tokens)) for cost, tokens in product(("zero", "positive"), token_cases)
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settlement",
    [
        pytest.param({}, id="release"),
        pytest.param({"action": "charge", "cost_usd": 1}, id="charge"),
    ],
)
async def test_budget_hold_cursor_is_stable_and_company_scoped(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
    settlement: dict[str, object],
) -> None:
    first_attempt, tied_attempt = "a" * 32, "c" * 32
    newer_attempt, foreign_attempt = "0" * 32, "d" * 32
    for attempt_id in (tied_attempt, ATTEMPT, first_attempt):
        await _reserve(hold_guard, attempt_id)
    await _reserve(hold_guard, foreign_attempt, FOREIGN)
    await db_session.execute(
        update(BudgetHoldTable).values(created_at=datetime(2026, 1, 1, tzinfo=UTC))
    )
    await _reserve(hold_guard, newer_attempt)
    await db_session.execute(
        update(BudgetHoldTable)
        .where(BudgetHoldTable.attempt_id == newer_attempt)
        .values(created_at=datetime(2026, 1, 2, tzinfo=UTC))
    )
    await db_session.commit()

    params = {"company_id": COMPANY, "limit": 2}
    first = await client.get(HOLDS, params=params)
    assert first.status_code == 200
    first_page = first.json()
    assert [item["attempt_id"] for item in first_page["items"]] == [first_attempt, ATTEMPT]
    assert first_page["next_cursor"] == ATTEMPT

    continuation = params | {"cursor": first_page["next_cursor"]}
    second = await client.get(HOLDS, params=continuation)
    assert second.status_code == 200
    second_page = second.json()
    assert [item["attempt_id"] for item in second_page["items"]] == [tied_attempt, newer_attempt]
    assert second_page["next_cursor"] == newer_attempt
    assert all(
        item["state"] == "open" and "evidence_ref" not in item
        for item in first_page["items"] + second_page["items"]
    )
    end = await client.get(HOLDS, params=params | {"cursor": second_page["next_cursor"], "limit": 1})
    assert end.status_code == 200
    assert end.json() == {"items": [], "next_cursor": None}

    settled = await client.post(RECONCILE, json=RELEASE | settlement)
    assert settled.status_code == 200
    resumed = await client.get(HOLDS, params=continuation | {"limit": 100})
    assert resumed.status_code == 200
    assert resumed.json() == {"items": second_page["items"], "next_cursor": None}

    for cursor in (foreign_attempt, "f" * 32):
        rejected = await client.get(
            HOLDS, params=params | {"cursor": cursor}, headers=_token("board"),
        )
        assert rejected.status_code == 400
        assert rejected.json()["detail"] == "budget_hold_cursor_invalid"

    for limit in (0, 101):
        response = await client.get(HOLDS, params=params | {"limit": limit})
        assert response.status_code == 422


@pytest.mark.asyncio
async def test_budget_hold_routes_enforce_scope_and_company_selectors(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard, direct_events: list,
) -> None:
    await _reserve(hold_guard, ATTEMPT, FOREIGN)
    await db_session.commit()

    denied = (
        await client.get(HOLDS, params={"company_id": FOREIGN}),
        await client.get(HOLDS, params={"company_id": COMPANY}, headers=_token("writer")),
        await client.post(
            RECONCILE, json=RELEASE | {"action": "charge", "cost_usd": 1}, headers=_token("reader"),
        ),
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
    assert direct_events == []


@pytest.mark.asyncio
async def test_budget_hold_reconcile_requires_configured_operator(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
    direct_events: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reserve(hold_guard, ATTEMPT)
    await db_session.commit()
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "control_plane_operators_json", "")
    del client.headers["X-Control-Plane-Operator-Token"]

    result = await client.post(RECONCILE, json=RELEASE | {"action": "charge", "cost_usd": 1})
    assert result.status_code == 403
    opened = await client.get(HOLDS, params={"company_id": COMPANY})
    assert opened.status_code == 200
    assert [item["attempt_id"] for item in opened.json()["items"]] == [ATTEMPT]
    assert direct_events == []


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
        pytest.param({"action": "charge", "cost_usd": "0.25"}, id="string-cost"),
        pytest.param({"action": "charge", "cost_usd": 0.1, "input_tokens": -1}, id="negative-tokens"),
        pytest.param({"action": "charge", "cost_usd": 1, "input_tokens": True}, id="boolean-tokens"),
        pytest.param({"action": "charge", "cost_usd": 1, "input_tokens": 0.5}, id="fractional-tokens"),
        pytest.param({"action": "charge", "cost_usd": 1, "output_tokens": "1"}, id="string-tokens"),
        pytest.param({"action": "charge", "cost_usd": 1, "output_tokens": 2**31}, id="large-tokens"),
        pytest.param({"cost_usd": 0}, id="release-with-cost"),
        pytest.param({"input_tokens": 0}, id="release-with-tokens"),
    ],
)
async def test_budget_hold_reconcile_rejects_malformed_requests(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
    change: dict[str, object], direct_events: list,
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
    assert direct_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "cost", "direct_events"),
    [
        pytest.param("release", None, False, id="release"),
        pytest.param("charge", 0.25, False, id="charge"),
        pytest.param("charge", 0.0, False, id="verified-zero-charge"),
        pytest.param("charge", 0.25, True, id="observer-error"),
    ],
    indirect=["direct_events"],
)
async def test_budget_hold_recovery_replays_and_audits(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
    action: str, cost: float | None, direct_events: list[tuple[Event, str | None]],
) -> None:
    await _reserve(hold_guard, ATTEMPT)
    await db_session.commit()
    body = RELEASE | {"action": action}
    if cost is not None:
        body.update(cost_usd=cost, input_tokens=3, output_tokens=5)

    result = await client.post(RECONCILE, json=body)
    assert result.status_code == 200
    expected_events = 0 if cost is None else 1
    assert len(direct_events) == expected_events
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
    assert opened.json() == {"items": [], "next_cursor": None}

    usage = await client.get(f"{API}/budgets/usage", params={"company_id": COMPANY})
    assert usage.status_code == 200
    if cost is None:
        assert usage_id is None
        assert usage.json()["usage"] == []
    else:
        assert usage_id
        (charge,) = usage.json()["usage"]
        ((event, committed_budget_id),) = direct_events
        assert committed_budget_id == charge["budget_id"]
        assert event.event_type == EventTypes.BUDGET_USAGE_RECORDED
        assert (event.source_agent, event.metadata.trace_id) == ("test-agent", TRACE)
        payload = BudgetUsageRecordedPayload.model_validate(event.payload)
        assert payload.model_dump() == event.payload
        assert (payload.usage_id, payload.budget_id, payload.company_id) == (usage_id, committed_budget_id, COMPANY)
        assert (payload.cost_usd, payload.model, payload.trace_id) == (cost, MODEL, TRACE)
        assert (payload.input_tokens, payload.output_tokens) == (3, 5)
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
    assert len(direct_events) == expected_events


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,body", [
    pytest.param(r'"\u0061ction":"charge",', RELEASE, id="escaped-action"),
    pytest.param('"company_id":"cmp_hold_api_foreign",', RELEASE, id="company"),
    pytest.param('"dispatcher_stopped":false,', RELEASE, id="dispatcher"),
    pytest.param('"reason":"first",', RELEASE, id="reason"),
    pytest.param('"evidence_ref":"receipt:other",', RELEASE, id="evidence"),
    pytest.param('"cost_usd":2,', RELEASE | {"action": "charge", "cost_usd": 1}, id="cost"),
])
async def test_budget_hold_reconcile_rejects_duplicate_json_keys(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard,
    direct_events: list, prefix: str, body: dict[str, object],
) -> None:
    await _reserve(hold_guard, ATTEMPT)
    await db_session.commit()
    response = await client.post(RECONCILE, content="{" + prefix + json.dumps(body)[1:],
                                 headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert (await client.get(HOLDS, params={"company_id": COMPANY})).json()["items"][0]["state"] == "open"
    assert (await client.get(f"{API}/budgets/usage", params={"company_id": COMPANY})).json()["usage"] == []
    assert direct_events == []


@pytest.mark.asyncio
async def test_budget_hold_attempt_ids_are_url_safe(hold_guard: BudgetGuard) -> None:
    for attempt_id in ("slash/id", ".", "..", "has space", "percent%", "fragment#", "café"):
        with pytest.raises(ValueError, match="^budget_hold_invalid_attempt_id$"):
            await _reserve(hold_guard, attempt_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt_id", ["knowledge-01", "agents-01", "hold.v1_~ok-01"])
async def test_budget_operator_can_release_each_attempt(
    client: AsyncClient, db_session: AsyncSession, hold_guard: BudgetGuard, attempt_id: str,
) -> None:
    await _reserve(hold_guard, attempt_id)
    await db_session.commit()
    result = await client.post(
        f"{HOLDS}/{attempt_id}/reconcile", json=RELEASE, headers=_token("writer"),
    )
    assert result.status_code == 200
    assert result.json()["attempt_id"] == attempt_id
    assert result.json()["state"] == "released"
