"""Store the Dev owner's project-scoped QA delivery expectation."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261001_dev_qa_handoff"
down_revision = "20261001_delivery_retention"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dev_agent_tasks", sa.Column("gitlab_project_id", sa.Integer()))
    op.add_column("dev_agent_tasks", sa.Column("qa_handoff", sa.JSON().with_variant(JSONB(), "postgresql")))
    op.create_index(
        "uq_dev_tasks_gitlab_mr",
        "dev_agent_tasks",
        ["gitlab_project_id", "mr_iid"],
        unique=True,
    )


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE dev_agent_tasks IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(sa.text(
        "SELECT 1 FROM dev_agent_tasks WHERE gitlab_project_id IS NOT NULL "
        "OR (qa_handoff IS NOT NULL AND CAST(qa_handoff AS TEXT) <> 'null') LIMIT 1"
    )):
        raise RuntimeError("Dev QA handoff downgrade requires empty durable project and handoff fields")
    op.drop_index("uq_dev_tasks_gitlab_mr", table_name="dev_agent_tasks")
    op.drop_column("dev_agent_tasks", "qa_handoff")
    op.drop_column("dev_agent_tasks", "gitlab_project_id")
