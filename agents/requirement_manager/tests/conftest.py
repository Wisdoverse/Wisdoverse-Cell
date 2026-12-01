"""
Unit Test Fixtures

Provides database sessions and other fixtures for unit tests.
"""
import sys
from pathlib import Path

# Ensure the project root is on the Python path before other imports.
_project_root = Path(__file__).parent.parent.parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

import os
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

# Test environment configuration.
os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_PORT", "5433")
os.environ.setdefault("POSTGRES_DB", "wisdoverse-cell_test")
os.environ.setdefault("POSTGRES_USER", "test")
os.environ.setdefault("POSTGRES_PASSWORD", "test")

# Import all models so SQLAlchemy registers them.
from agents.requirement_manager.models import Base
from shared.testing.postgres import postgres_test_session


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Use a private PostgreSQL schema for this test."""
    async with postgres_test_session(Base.metadata) as session:
        yield session


@pytest.fixture
def sample_usage_data():
    """Sample LLM usage data."""
    return {
        "agent_id": "requirement-manager",
        "task_type": "extraction",
        "model": "claude-sonnet-4-20250514",
        "input_tokens": 1000,
        "output_tokens": 500,
        "cost_usd": 0.0105,
        "latency_ms": 1200,
        "success": True
    }
