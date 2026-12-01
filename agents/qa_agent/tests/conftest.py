"""
Test Fixtures - qa_agent
"""

import os
import sys
from pathlib import Path
from typing import AsyncGenerator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

# Ensure project root is in sys.path
_project_root = Path(__file__).parent.parent.parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

# Set test environment variables
os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_PORT", "5433")
os.environ.setdefault("POSTGRES_DB", "wisdoverse-cell_test")
os.environ.setdefault("POSTGRES_USER", "test")
os.environ.setdefault("POSTGRES_PASSWORD", "test")

from agents.qa_agent.models.base import Base
from agents.qa_agent.models.qa import QAAcceptanceResult, QAAcceptanceRun  # noqa: F401
from shared.testing import dispose_module_engines
from shared.testing.postgres import postgres_test_session
from tests.helpers.gitlab_source import serve_gitlab_source


@pytest_asyncio.fixture(autouse=True)
async def _isolate_module_pools() -> AsyncGenerator[None, None]:
    """Prevent cross-loop pool bleed via `shared.testing.dispose_module_engines`."""
    async with dispose_module_engines():
        yield


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Use a private PostgreSQL schema for this test."""
    async with postgres_test_session(Base.metadata) as session:
        yield session


@pytest.fixture
def mock_event_bus():
    """Mock EventBus"""
    bus = AsyncMock()
    return bus


@pytest.fixture
def gitlab_source_server():
    with serve_gitlab_source() as server:
        yield server
