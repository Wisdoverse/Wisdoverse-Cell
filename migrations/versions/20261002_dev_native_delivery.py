"""Persist native Dev child identity and provider submission checkpoints."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261002_dev_native_delivery"
down_revision = "20261001_dev_qa_handoff"
branch_labels = None
depends_on = None


def upgrade() -> None:
    payload = sa.JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
    op.add_column("dev_agent_tasks", sa.Column("native_child", payload))
    op.add_column("dev_agent_tasks", sa.Column("native_dispatch", payload))


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE dev_agent_tasks IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(sa.text(
        "SELECT 1 FROM dev_agent_tasks WHERE native_child IS NOT NULL OR native_dispatch IS NOT NULL LIMIT 1"
    )):
        raise RuntimeError("Native Dev delivery downgrade requires empty native evidence fields")
    op.drop_column("dev_agent_tasks", "native_dispatch")
    op.drop_column("dev_agent_tasks", "native_child")
