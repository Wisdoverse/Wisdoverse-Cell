"""Verify QA rollback and event replay with PostgreSQL."""

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.schema import CreateSchema, DropSchema

from agents.qa_agent.core.acceptance_execution_use_cases import QAPersistenceError
from agents.qa_agent.db.database import DatabaseManager
from agents.qa_agent.db.unit_of_work import SqlAlchemyQAUnitOfWork
from agents.qa_agent.models.qa import QAAcceptanceRun, QAEventOutbox
from agents.qa_agent.service.agent import QAAgent
from shared.schemas.event import Event, EventTypes


@pytest.mark.requires_infra
@pytest.mark.asyncio
async def test_event_replay_persists_run_and_outbox_after_commit_failure(monkeypatch):
    database_url = os.environ.get("TEST_DATABASE_URL", "")
    if not database_url.startswith("postgresql+asyncpg://"):
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL fixture.")

    schema = f"qa_replay_{uuid4().hex}"
    db = DatabaseManager(database_url=database_url)
    db.engine.update_execution_options(schema_translate_map={None: schema})
    async with db.engine.begin() as connection:
        await connection.execute(CreateSchema(schema))

    try:
        await db.create_tables()
        notifier, publisher = AsyncMock(), AsyncMock()
        notifier.notify_all.return_value = {}
        publisher.publish.return_value = True
        qa = QAAgent(db=db, notifier=notifier, event_publisher=publisher)
        event = Event.create(
            event_type=EventTypes.QA_RUN_REQUESTED,
            source_agent="dev-agent",
            payload={
                "agent_name": "dev-agent",
                "gitlab_project_id": 42,
                "mr_iid": 12,
                "commit_sha": "a" * 40,
            },
        )

        async def fail_commit(uow):
            raise OSError("Synthetic database commit failure.")

        with monkeypatch.context() as fault:
            fault.setattr(SqlAlchemyQAUnitOfWork, "commit", fail_commit)
            with pytest.raises(QAPersistenceError):
                await qa.handle_event(event)

        publisher.publish.assert_not_awaited()
        notifier.notify_all.assert_not_awaited()
        async with db.session() as session:
            assert (await session.scalars(select(QAAcceptanceRun))).all() == []
            assert (await session.scalars(select(QAEventOutbox))).all() == []

        await qa.handle_event(event)
        await qa.handle_event(event)

        publisher.publish.assert_awaited_once()
        notifier.notify_all.assert_awaited_once()
        async with db.session() as session:
            run = (await session.scalars(select(QAAcceptanceRun))).one()
            outbox = (await session.scalars(select(QAEventOutbox))).one()
            assert run.trigger_event_id == event.event_id
            assert (run.gitlab_project_id, run.mr_iid, run.commit_sha) == (42, 12, "a" * 40)
            assert run.l0_status == "ERROR"
            assert outbox.payload["run_id"] == run.id
            assert outbox.status == "published"
            assert {"commit_sha", "mr_iid", "gitlab_project_id"}.isdisjoint(outbox.payload)
    finally:
        async with db.engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True))
        await db.close()
