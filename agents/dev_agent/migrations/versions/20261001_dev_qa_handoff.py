"""Add owner-local QA delivery evidence to the rehearsed Dev schema."""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261001_dev_qa_handoff"
down_revision = "20261001_dev_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("dev_agent_tasks", sa.Column("gitlab_project_id", sa.Integer()))
    op.add_column("dev_agent_tasks", sa.Column("qa_handoff", sa.JSON().with_variant(JSONB(), "postgresql")))
    op.create_index(
        "uq_dev_tasks_gitlab_mr",
        "dev_agent_tasks",
        ["gitlab_project_id", "mr_iid"],
        unique=True,
    )


def downgrade() -> None:
    if not context.config.attributes.get("allow_destructive_baseline"):
        raise RuntimeError("QA handoff downgrade is restricted to the fresh-schema rehearsal")
    op.drop_index("uq_dev_tasks_gitlab_mr", table_name="dev_agent_tasks")
    op.drop_column("dev_agent_tasks", "qa_handoff")
    op.drop_column("dev_agent_tasks", "gitlab_project_id")
