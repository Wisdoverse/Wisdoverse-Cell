"""Persist native Dev child identity and provider submission checkpoints."""

import sqlalchemy as sa
from alembic import context, op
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
    if not context.config.attributes.get("allow_destructive_baseline"):
        raise RuntimeError("Native Dev delivery downgrade is restricted to the fresh-schema rehearsal")
    op.drop_column("dev_agent_tasks", "native_dispatch")
    op.drop_column("dev_agent_tasks", "native_child")
