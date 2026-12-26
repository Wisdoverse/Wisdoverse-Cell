"""Primary database readiness probe."""

from sqlalchemy import text
from structlog import BoundLogger

from .base_database import BaseDatabaseManager


async def database_is_ready(
    manager: BaseDatabaseManager,
    logger: BoundLogger,
    *,
    failure_event: str = "health_check_db_failed",
) -> bool:
    """Check readiness through the primary database session."""
    try:
        async with manager.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error(failure_event, error_type=type(exc).__name__)
        return False
    return True
