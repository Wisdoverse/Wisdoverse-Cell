import asyncio
from contextlib import asynccontextmanager
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]

PROBE_STEPS = ["enter", "SELECT 1", "exit"]


class ProbeDatabase:
    def __init__(self, fail_at=None, error=None):
        self.fail_at = fail_at
        self.error = error
        self.steps = []

    @asynccontextmanager
    async def session(self):
        self.steps.append("enter")
        if self.fail_at == "enter":
            raise self.error
        try:
            yield SimpleNamespace(execute=self.execute)
        finally:
            self.steps.append("exit")
            if self.fail_at == "exit":
                raise self.error

    async def execute(self, statement):
        self.steps.append(str(statement))
        if self.fail_at == "query":
            raise self.error


@pytest.fixture(
    params=[
        ("agents.chat_agent", "ChatAgent"),
        ("agents.dev_agent", "Dev"),
        ("agents.pjm_agent", "PJM"),
        ("agents.qa_agent", "QA"),
        ("agents.requirement_manager", "Requirement"),
        ("services.orchestration.coordinator", "Coordinator"),
        ("shared.capabilities.analysis", "Analysis"),
        ("shared.capabilities.evolution", "Evolution"),
        ("shared.capabilities.sync", "Sync"),
    ],
    ids=lambda adapter: adapter[1],
)
def adapter(request, monkeypatch):
    package, name = request.param
    module = import_module(f"{package}.db.health_store")
    logger = Mock()
    monkeypatch.setattr(module, "logger", logger)
    event = "health_check_db_failed"
    if name == "Coordinator":
        event = "coordinator_health_check_db_failed"
    return getattr(module, f"SqlAlchemy{name}HealthStore"), logger, event


@pytest.fixture(params=["enter", "query", "exit"])
def failure(request):
    stage = request.param
    return stage, ["enter"] if stage == "enter" else PROBE_STEPS


async def test_readiness_executes_one_probe_and_exits(adapter):
    store, logger, _ = adapter
    db = ProbeDatabase()

    assert await store(db).is_database_ready() is True
    assert db.steps == PROBE_STEPS
    assert logger.mock_calls == []


async def test_readiness_failure_logs_only_event_and_error_type(adapter, failure):
    store, logger, event = adapter
    stage, expected_steps = failure
    db = ProbeDatabase(stage, RuntimeError("synthetic-driver-error-text"))

    assert await store(db).is_database_ready() is False
    assert db.steps == expected_steps
    assert logger.mock_calls == [call.error(event, error_type="RuntimeError")]


async def test_readiness_propagates_cancellation(adapter, failure):
    store, logger, _ = adapter
    stage, expected_steps = failure
    error = asyncio.CancelledError()
    db = ProbeDatabase(stage, error)

    with pytest.raises(asyncio.CancelledError) as raised:
        await store(db).is_database_ready()

    assert raised.value is error
    assert db.steps == expected_steps
    assert logger.mock_calls == []
