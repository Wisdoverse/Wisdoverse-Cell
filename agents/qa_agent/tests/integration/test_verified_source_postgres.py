"""QA event and authenticated API smoke through PostgreSQL and pinned GitLab fixtures."""

import asyncio
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from agents.qa_agent.app.main import app
from agents.qa_agent.db.database import DatabaseManager
from agents.qa_agent.models.qa import QAAcceptanceRun, QAEventOutbox
from agents.qa_agent.service.agent import QAAgent
from shared.config import settings
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import QAAcceptanceCompletedPayload

pytestmark = [pytest.mark.requires_infra, pytest.mark.asyncio]


async def test_verified_source_persists_event_and_manual_api_receipts(
    gitlab_source_server, monkeypatch
):
    database_url = os.environ.get("TEST_QA_VERIFIED_DATABASE_URL")
    if not database_url or not database_url.startswith("postgresql+asyncpg://"):
        pytest.skip("Set TEST_QA_VERIFIED_DATABASE_URL to an isolated PostgreSQL database.")
    fixture = gitlab_source_server
    monkeypatch.setattr(settings, "gitlab_api_url", fixture.url)
    monkeypatch.setattr(settings, "gitlab_project_id", "42")
    monkeypatch.setattr(settings, "gitlab_qa_token", SecretStr("synthetic"))
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-qa-key")
    db = DatabaseManager(database_url=database_url)
    schema = f"qa_verified_{uuid4().hex}"
    db.engine.update_execution_options(schema_translate_map={None: schema})
    async with db.engine.begin() as connection:
        await connection.execute(sa.schema.CreateSchema(schema))
    notifier = AsyncMock()
    notifier.notify_all.return_value = {}
    publisher = AsyncMock()
    publisher.publish.return_value = True
    qa = QAAgent(db=db, notifier=notifier, event_publisher=publisher)
    monkeypatch.setattr("agents.qa_agent.api.qa.get_agent", lambda: qa)

    event = Event.create(
        event_type=EventTypes.QA_RUN_REQUESTED,
        source_agent="dev-agent",
        payload={
            "agent_name": "dev-agent",
            "gitlab_project_id": 42,
            "mr_iid": 1,
            "commit_sha": fixture.passing,
            "level": "all",
            "requested_by": "dev-agent",
        },
    )
    try:
        await db.create_tables()
        fixture.fault["kind"] = "missing-base"
        await qa.handle_event(event)
        unavailable = QAAcceptanceCompletedPayload.model_validate(
            publisher.publish.call_args.args[0].payload
        )
        assert unavailable.summary.l0_gate == "ERROR"
        assert unavailable.source_retryable is True
        assert unavailable.qa_trigger_event_id == event.event_id
        assert unavailable.source_evidence is None

        # A restarted QA runtime sees the same receipt. Dev review uses a fresh trigger.
        await db.close()
        qa = QAAgent(db=db, notifier=notifier, event_publisher=publisher)
        fixture.fault["kind"] = ""
        reads = len(fixture.requests)
        await qa.handle_event(event)
        assert len(fixture.requests) == reads
        publisher.publish.assert_awaited_once()

        retry = Event.create(
            event_type=event.event_type, source_agent=event.source_agent, payload=dict(event.payload)
        )
        await asyncio.gather(qa.handle_event(retry), qa.handle_event(retry))
        published = QAAcceptanceCompletedPayload.model_validate(
            publisher.publish.call_args.args[0].payload
        )
        assert published.summary.l0_gate == "PASS"
        assert (published.gitlab_project_id, published.mr_iid, published.commit_sha) == (
            42, 1, fixture.passing,
        )
        assert published.source_evidence.qa_trigger_event_id == retry.event_id
        assert published.run_id != unavailable.run_id

        async with db.session() as session:
            prior = await session.get(QAAcceptanceRun, unavailable.run_id)
            assert prior.trigger_event_id == event.event_id
            assert prior.commit_sha == fixture.passing
            assert prior.l0_status == "ERROR"
            assert prior.raw_report["source_retryable"] is True
            assert prior.raw_report["qa_trigger_event_id"] == event.event_id
            run = (await session.scalars(
                sa.select(QAAcceptanceRun).where(QAAcceptanceRun.trigger_event_id == retry.event_id)
            )).one()
            assert run.id == published.run_id
            assert run.commit_sha == fixture.passing
            assert run.target_path == "agents/dev_agent"
            assert run.raw_report["source_evidence"] == published.source_evidence.model_dump()
            checked_paths = [
                fixture.source_path,
                "agents/dev_agent/helpers.py",
                "agents/dev_agent/helpers/parser.py",
                "agents/dev_agent/tests/__init__.py",
            ]
            assert run.raw_report["checked_files"] == checked_paths
            assert [entry["path"] for entry in run.raw_report["source_manifest"]] == checked_paths
            outbox = (await session.scalars(
                sa.select(QAEventOutbox).where(
                    QAEventOutbox.payload["run_id"].astext.in_([unavailable.run_id, published.run_id])
                )
            )).all()
            assert len(outbox) == 2
            dispositions = {row.payload["run_id"]: row.payload for row in outbox}
            assert dispositions[unavailable.run_id]["qa_trigger_event_id"] == event.event_id
            assert {"gitlab_project_id", "mr_iid", "commit_sha"}.isdisjoint(dispositions[unavailable.run_id])
            assert dispositions[published.run_id]["source_evidence"] == published.source_evidence.model_dump()

        reads = len(fixture.requests)
        await qa.handle_event(retry)
        assert len(fixture.requests) == reads
        assert publisher.publish.await_count == 2

        headers = {"X-Internal-Key": "synthetic-qa-key"}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://qa", headers=headers
        ) as client:
            response = await client.post(
                "/api/v1/qa/run",
                json={"agent_name": "dev-agent", "gitlab_project_id": 42, "mr_iid": 2},
            )
            assert response.status_code == 200
            result = response.json()
            assert result["status"] == "failed"
            assert result["level"] == "l0"
            detail = await client.get(f"/api/v1/qa/runs/{result['run_id']}")
            assert detail.status_code == 200
            report = detail.json()["raw_report"]
            assert report["source_evidence"]["head_sha"] == fixture.failing
            assert report["source_evidence"]["qa_trigger_event_id"] is None

            fixture.fault["kind"] = "missing-refs"
            temporary = await client.post(
                "/api/v1/qa/run",
                json={"agent_name": "dev-agent", "gitlab_project_id": 42, "mr_iid": 2},
            )
            assert temporary.status_code == 200
            assert temporary.json()["status"] == "error"
            detail = await client.get(f"/api/v1/qa/runs/{temporary.json()['run_id']}")
            assert detail.status_code == 200
            report = detail.json()["raw_report"]
            assert report["source_retryable"] is True
            assert "qa_trigger_event_id" not in report
            assert "source_evidence" not in report
    finally:
        async with db.engine.begin() as connection:
            await connection.execute(sa.schema.DropSchema(schema, cascade=True))
        await db.close()
