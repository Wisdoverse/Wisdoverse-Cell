"""QA event and authenticated API smoke through PostgreSQL and pinned GitLab fixtures."""

import os
from unittest.mock import AsyncMock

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
    if not database_url:
        pytest.skip("Set TEST_QA_VERIFIED_DATABASE_URL to an isolated PostgreSQL database.")
    fixture = gitlab_source_server
    monkeypatch.setattr(settings, "gitlab_api_url", fixture.url)
    monkeypatch.setattr(settings, "gitlab_project_id", "42")
    monkeypatch.setattr(settings, "gitlab_qa_token", SecretStr("synthetic"))
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-qa-key")
    db = DatabaseManager(database_url=database_url)
    await db.create_tables()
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
        await qa.handle_event(event)
        published = QAAcceptanceCompletedPayload.model_validate(
            publisher.publish.call_args.args[0].payload
        )
        assert published.summary.l0_gate == "PASS"
        assert published.source_evidence.qa_trigger_event_id == event.event_id

        async with db.session() as session:
            run = await session.get(QAAcceptanceRun, published.run_id)
            assert run.commit_sha == fixture.passing
            assert run.target_path == "agents/dev_agent"
            assert run.raw_report["source_evidence"] == published.source_evidence.model_dump()
            outbox = (await session.scalars(sa.select(QAEventOutbox))).all()
            assert [row.payload["source_evidence"] for row in outbox] == [
                published.source_evidence.model_dump()
            ]
        reads = len(fixture.requests)
        await qa.handle_event(event)
        assert len(fixture.requests) == reads
        publisher.publish.assert_awaited_once()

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
    finally:
        await db.close()
