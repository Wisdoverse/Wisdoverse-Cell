"""HTTP acceptance for portable company-template import and export."""

from collections.abc import AsyncGenerator
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.api_routes.company_templates import create_company_template_router
from shared.control_plane.company_template_models import CompanyTemplateNameTable
from shared.control_plane.models import (
    AgentRole,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    CompanyContext,
    Goal,
)
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    AgentRoleTable,
    BudgetPolicyTable,
    CompanyContextTable,
    GoalTable,
)
from shared.control_plane.unit_of_work import ControlPlaneUnitOfWork
from tests.control_plane.test_execution_governance import _postgres_schema_factory

_TEMPLATE_ROW_COUNTS = select(
    *(
        select(func.count()).select_from(table).scalar_subquery()
        for table in (CompanyContextTable, CompanyTemplateNameTable, GoalTable, AgentRoleTable, BudgetPolicyTable)
    )
)


def _app(db_session: AsyncSession) -> FastAPI:
    app = FastAPI()

    async def get_uow() -> AsyncGenerator[ControlPlaneUnitOfWork, None]:
        uow = ControlPlaneUnitOfWork(db_session)
        try:
            yield uow
        except Exception:
            if not uow.completed:
                await uow.rollback()
            raise
        finally:
            if not uow.completed:
                await uow.rollback()

    app.include_router(create_company_template_router(get_uow=get_uow))
    return app


async def _seed_export_company(db_session: AsyncSession) -> CompanyContext:
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(
            company_id="cmp_template_source",
            name="Portable Source",
            mission="Run a repeatable company",
            metadata={
                "provider_account_id": "must-not-export",
                "playbooks": [
                    {
                        "key": "reporting",
                        "title": "Prepare reports",
                        "steps": [{"role_key": "role-001", "action": "Review the report"}],
                    }
                ],
            },
        )
    )
    await stores.goals.create_goal(
        Goal(
            company_id=company.company_id,
            title="Run reporting",
            description="Deliver a reviewed report",
            owner_agent_id="private-agent-id",
        )
    )
    await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=company.company_id,
            agent_id="private-manager-id",
            display_name="Manager",
            role="manager",
        )
    )
    budget = await stores.budgets.create_budget_policy(
        BudgetPolicy(
            company_id=company.company_id,
            scope=BudgetScope.AGENT,
            scope_id="private-agent-id",
            period=BudgetPeriod.MONTHLY,
            limit_usd=75.0,
            warning_threshold=0.65,
            model_allowlist=["model-sample"],
        )
    )
    await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=company.company_id,
            agent_id="private-agent-id",
            display_name="Reporter",
            role="analyst",
            title="Reporting analyst",
            reports_to_agent_id="private-manager-id",
            budget_policy_id=budget.budget_id,
            responsibilities=["Prepare reports"],
            permissions=["reports:read"],
            adapter_type="http",
            adapter_config={"base_url": "http://10.0.0.7/private"},
            metadata={"skill_references": ["skill:reporting-v1"], "private": "excluded"},
        )
    )
    await db_session.flush()
    return company


@pytest.mark.asyncio
async def test_template_export_import_creates_paused_unprivileged_records(
    db_session: AsyncSession,
) -> None:
    source = await _seed_export_company(db_session)
    await db_session.commit()
    app = _app(db_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exported = await client.get(f"/companies/{source.company_id}/template")
        assert exported.status_code == 200
        payload = exported.json()
        assert payload["company"] == {
            "name": "Portable Source",
            "mission": "Run a repeatable company",
        }
        assert payload["playbooks"][0]["key"] == "reporting"
        assert payload["roles"][0]["reports_to_key"] == "role-002"
        assert payload["goals"][0]["owner_role_key"] == "role-001"
        assert payload["roles"][0]["budget_key"] == payload["budgets"][0]["local_key"]
        assert payload["budgets"][0]["scope"] == "agent"
        assert payload["budgets"][0]["scope_key"] == "role-001"
        serialized = str(payload)
        for private_value in (
            source.company_id,
            "private-agent-id",
            "10.0.0.7",
            "provider_account_id",
            "must-not-export",
        ):
            assert private_value not in serialized

        payload["company"]["name"] = "Portable Copy"
        imported = await client.post(
            "/company-templates/import",
            json={"template": payload, "permissions_reviewed": True},
        )

    assert imported.status_code == 201
    result = imported.json()
    assert result["company_id"] != source.company_id
    assert set(result["goal_ids"]) == {payload["goals"][0]["local_key"]}
    assert set(result["role_ids"]) == {role["local_key"] for role in payload["roles"]}

    stores = ControlPlaneStores(db_session)
    imported_company = await stores.companies.get_company(result["company_id"])
    assert imported_company is not None
    assert imported_company.metadata == {
        "playbooks": payload["playbooks"],
        "template_import": True,
    }
    created_roles = await stores.agent_registry.list_agent_roles(
        company_id=result["company_id"],
        limit=200,
    )
    created_role = next(
        role
        for role in created_roles
        if role.role_id == result["role_ids"][payload["roles"][0]["local_key"]]
    )
    assert created_role is not None
    assert created_role.status == "paused"
    assert created_role.adapter_type == "builtin"
    assert created_role.adapter_config == {}
    assert created_role.permissions == []
    assert created_role.metadata["template_import"]["permissions_reviewed"] is True
    assert created_role.metadata["template_import"]["requested_permissions"] == ["reports:read"]
    assert created_role.budget_policy_id is not None
    assert created_role.reports_to_agent_id is not None
    assert created_role.agent_id == "private-agent-id" or created_role.agent_id.startswith("agent_")
    imported_budgets = await stores.budgets.list_budget_policies(
        company_id=result["company_id"], limit=100
    )
    assert len(imported_budgets) == 1
    imported_budget = imported_budgets[0]
    assert imported_budget.status == "paused"
    assert imported_budget.company_id == result["company_id"]
    assert imported_budget.scope == BudgetScope.AGENT
    assert imported_budget.scope_id == created_role.agent_id
    assert imported_budget.limit_usd == 75.0
    assert imported_budget.warning_threshold == 0.65
    assert imported_budget.metadata["template_import"]["paused_for_operator_review"] is True

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        round_trip = await client.get(f"/companies/{result['company_id']}/template")
    assert round_trip.status_code == 200
    assert round_trip.json()["budgets"] == payload["budgets"]
    assert round_trip.json()["roles"] == payload["roles"]
    assert round_trip.json()["goals"] == payload["goals"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("section", "limit"), [("goals", 500), ("roles", 200), ("budgets", 500)])
async def test_template_export_accepts_the_limit_and_rejects_overflow(
    db_session: AsyncSession,
    section: Literal["goals", "roles", "budgets"],
    limit: int,
) -> None:
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_template_limits", name="Template Limits")
    )

    async def add_record(index: int) -> None:
        if section == "goals":
            await stores.goals.create_goal(
                Goal(company_id=company.company_id, title=f"Goal {index}")
            )
        elif section == "roles":
            await stores.agent_registry.create_agent_role(
                AgentRole(
                    company_id=company.company_id,
                    agent_id=f"private-agent-{index}",
                    display_name=f"Role {index}",
                    role="operator",
                )
            )
        else:
            await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company.company_id,
                    scope=BudgetScope.COMPANY,
                    period=BudgetPeriod.MONTHLY,
                    limit_usd=index + 1.0,
                )
            )

    for index in range(limit):
        await add_record(index)
    if section == "budgets":
        work_budget = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company.company_id,
                scope=BudgetScope.WORK_ITEM,
                scope_id="private-work-item",
                period=BudgetPeriod.MONTHLY,
                limit_usd=1.0,
            )
        )
        await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company.company_id,
                agent_id="private-scoped-agent",
                display_name="Scoped Role",
                role="operator",
                budget_policy_id=work_budget.budget_id,
            )
        )
    await db_session.commit()

    endpoint = f"/companies/{company.company_id}/template"
    async with AsyncClient(
        transport=ASGITransport(app=_app(db_session)), base_url="http://test"
    ) as client:
        at_limit = await client.get(endpoint)
        assert at_limit.status_code == 200
        assert len(at_limit.json()[section]) == limit
        assert company.company_id not in at_limit.text
        assert "private-agent-" not in at_limit.text
        assert "private-work-item" not in at_limit.text
        if section == "budgets":
            assert all(budget["scope"] == "company" for budget in at_limit.json()["budgets"])
            assert at_limit.json()["roles"][0]["budget_key"] is None

        await add_record(limit)
        await db_session.commit()
        overflow = await client.get(endpoint)
        assert overflow.status_code == 422
        assert overflow.json() == {"detail": "company_template_export_limit_exceeded"}
        assert (
            overflow.headers["X-Error-Code"]
            == "control_plane.company_template_export_limit_exceeded"
        )
        assert not db_session.in_transaction()

        # The read-only failure does not alter any of the persisted records.
        retry = await client.get(endpoint)
        assert retry.status_code == overflow.status_code
        assert retry.json() == overflow.json()


@pytest.mark.asyncio
async def test_template_import_requires_permission_review_and_rejects_name_collision(
    db_session: AsyncSession,
) -> None:
    source = await _seed_export_company(db_session)
    await db_session.commit()
    app = _app(db_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        template = (await client.get(f"/companies/{source.company_id}/template")).json()
        blocked = await client.post(
            "/company-templates/import",
            json={"template": template, "permissions_reviewed": False},
        )
        collision = await client.post(
            "/company-templates/import",
            json={"template": template, "permissions_reviewed": True},
        )

    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "company_template_permissions_review_required"
    assert collision.status_code == 409
    assert collision.json()["detail"] == "company_template_name_collision"


async def _assert_template_import_preserves_expanded_name_keys(db_session: AsyncSession) -> None:
    template = {
        "schema_version": "1.0",
        "company": {"name": "", "mission": ""},
        "goals": [],
        "roles": [],
        "playbooks": [],
    }
    names_and_keys = (
        ("ß" * 128 + "X", "ss" * 128 + "x"),
        ("ß" * 128 + "Y", "ss" * 128 + "y"),
        ("\ufb03" * 256, "ffi" * 256),
    )
    expected_names = {}
    expected_reservations = {}
    async with AsyncClient(
        transport=ASGITransport(app=_app(db_session), raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        for name, normalized_key in names_and_keys:
            template["company"]["name"] = name
            response = await client.post(
                "/company-templates/import", json={"template": template, "permissions_reviewed": True}
            )
            assert response.status_code == 201, f"Expected to reserve a {len(normalized_key)}-character key"
            company_id = response.json()["company_id"]
            expected_names[company_id] = name
            expected_reservations[normalized_key] = company_id
        template["company"]["name"] = "ẞ" * 128 + "x"
        collision = await client.post(
            "/company-templates/import", json={"template": template, "permissions_reviewed": True}
        )

    assert collision.status_code == 409
    assert collision.json() == {"detail": "company_template_name_collision"}
    assert not db_session.in_transaction()
    companies = await db_session.execute(select(CompanyContextTable.company_id, CompanyContextTable.name))
    reservations = await db_session.execute(
        select(CompanyTemplateNameTable.normalized_name, CompanyTemplateNameTable.company_id)
    )
    assert len(expected_names) == 3
    assert dict(companies.all()) == expected_names
    assert dict(reservations.all()) == expected_reservations


@pytest.mark.asyncio
async def test_sqlite_template_import_preserves_expanded_name_keys(db_session: AsyncSession) -> None:
    await _assert_template_import_preserves_expanded_name_keys(db_session)


@pytest.mark.asyncio
async def test_postgres_template_import_preserves_expanded_name_keys() -> None:
    async with _postgres_schema_factory("test_template_expanded_names") as factory, factory() as session:
        await _assert_template_import_preserves_expanded_name_keys(session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_name", "import_name", "newer_matches", "expected_status"),
    [
        pytest.param("Portable Target", "  PORTABLE TARGET  ", 499, 409, id="inside-search-limit"),
        pytest.param("Portable Target", "  PORTABLE TARGET  ", 500, 409, id="past-search-limit"),
        pytest.param("Straße Reporting", "  STRASSE REPORTING  ", 0, 409, id="unicode-casefold"),
        pytest.param("Portable Target Inc", "Portable Target", 541, 201, id="distinct-name"),
        pytest.param("Portable Target", "Portable Target", 541, 409, id="late-exact-name"),
    ],
)
async def test_template_import_checks_the_full_company_name(
    db_session: AsyncSession, stored_name: str, import_name: str, newer_matches: int,
    expected_status: int,
) -> None:
    source = await _seed_export_company(db_session)
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    if newer_matches:
        newer = created_at + timedelta(days=1)
        await db_session.execute(
            insert(CompanyContextTable),
            [
                {
                    "company_id": f"cmp_related_{index:03d}",
                    "name": f"Reporting partner {index}",
                    "mission": f"Prepare reports for {import_name.strip()}",
                    "created_at": newer,
                    "updated_at": newer,
                }
                for index in range(newer_matches)
            ],
        )
    await ControlPlaneStores(db_session).companies.create_company(
        CompanyContext(
            company_id="cmp_existing_target", name=stored_name,
            created_at=created_at, updated_at=created_at,
        )
    )
    normalized_name = import_name.strip().casefold()
    assert await db_session.get(CompanyTemplateNameTable, normalized_name) is None
    before = (await db_session.execute(_TEMPLATE_ROW_COUNTS)).one()
    await db_session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=_app(db_session)), base_url="http://test"
    ) as client:
        exported = await client.get(f"/companies/{source.company_id}/template")
        assert exported.status_code == 200
        template = exported.json()
        template["company"]["name"] = import_name
        response = await client.post(
            "/company-templates/import", json={"template": template, "permissions_reviewed": True}
        )

    assert not db_session.in_transaction()
    after = (await db_session.execute(_TEMPLATE_ROW_COUNTS)).one()
    assert response.status_code == expected_status
    reservation = await db_session.get(CompanyTemplateNameTable, normalized_name)
    if expected_status == 409:
        assert after == before
        assert reservation is None
        assert response.json() == {"detail": "company_template_name_collision"}
    else:
        assert tuple(a - b for a, b in zip(after, before, strict=True)) == (1, 1, 1, 2, 1)
        assert reservation is not None
        assert reservation.company_id == response.json()["company_id"]


@pytest.mark.asyncio
async def test_template_import_rejects_invalid_refs_and_unsupported_top_level_input(
    db_session: AsyncSession,
) -> None:
    app = _app(db_session)
    template = {
        "schema_version": "1.0",
        "company": {"name": "New Portable Company", "mission": ""},
        "goals": [],
        "roles": [],
        "playbooks": [],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        unsupported = await client.post(
            "/company-templates/import",
            json={
                "template": template,
                "permissions_reviewed": True,
                "database_url": "postgres://private",
            },
        )
        invalid = await client.post(
            "/company-templates/import",
            json={
                "template": {
                    **template,
                    "goals": [{"local_key": "g1", "title": "Goal", "parent_key": "missing"}],
                },
                "permissions_reviewed": True,
            },
        )

    assert unsupported.status_code == 422
    assert unsupported.json()["detail"] == "invalid_company_template"
    assert invalid.status_code == 422
    assert invalid.json()["detail"] == "invalid_company_template"
    assert "postgres://private" not in str(unsupported.json())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "references"),
    [
        pytest.param(("company", "name"), (), id="company-name"),
        pytest.param(("goals", 1, "local_key"), (("goals", 0, "parent_key"),), id="parent-goal"),
        pytest.param(("goals", 0, "title"), (), id="goal-title"),
        pytest.param(("roles", 1, "local_key"), (("roles", 0, "reports_to_key"),), id="manager"),
        pytest.param(
            ("roles", 0, "local_key"),
            (
                ("roles", 1, "reports_to_key"),
                ("goals", 0, "owner_role_key"),
                ("budgets", 0, "scope_key"),
                ("playbooks", 0, "steps", 0, "role_key"),
            ),
            id="role",
        ),
        pytest.param(("roles", 0, "display_name"), (), id="role-display-name"),
        pytest.param(("roles", 0, "role"), (), id="role-type"),
        pytest.param(("budgets", 0, "local_key"), (("roles", 0, "budget_key"),), id="budget"),
        pytest.param(("playbooks", 0, "key"), (), id="playbook-key"),
        pytest.param(("playbooks", 0, "title"), (), id="playbook-title"),
        pytest.param(("playbooks", 0, "steps", 0, "role_key"), (), id="playbook-role-key"),
        pytest.param(("playbooks", 0, "steps", 0, "action"), (), id="playbook-action"),
    ],
)
async def test_template_import_rejects_blank_values_without_writes(
    db_session: AsyncSession,
    path: tuple[str | int, ...],
    references: tuple[tuple[str | int, ...], ...],
) -> None:
    source = await _seed_export_company(db_session)
    before = (await db_session.execute(_TEMPLATE_ROW_COUNTS)).one()
    await db_session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=_app(db_session)), base_url="http://test"
    ) as client:
        exported = await client.get(f"/companies/{source.company_id}/template")
        assert exported.status_code == 200
        template = exported.json()
        template["company"]["name"] = "Portable Blank Value Copy"
        template["goals"].append({"local_key": "reporting-program", "title": "Reporting program"})
        template["goals"][0]["parent_key"] = "reporting-program"
        invalid = deepcopy(template)
        if path == ("roles", 0, "local_key"):
            invalid["roles"][0]["reports_to_key"] = None
        # Coupled references trim to the same value as their target key.
        for field_path in (path, *references):
            record = invalid
            for part in field_path[:-1]:
                record = record[part]
            record[field_path[-1]] = "\u00a0" if references and field_path == path else " \t"

        rejected = await client.post(
            "/company-templates/import", json={"template": invalid, "permissions_reviewed": True}
        )

        assert not db_session.in_transaction()
        after = (await db_session.execute(_TEMPLATE_ROW_COUNTS)).one()
        assert (rejected.status_code, after) == (422, before)
        assert rejected.json() == {"detail": "invalid_company_template"}
        await db_session.rollback()

        retry = await client.post(
            "/company-templates/import", json={"template": template, "permissions_reviewed": True}
        )
        assert retry.status_code == 201
