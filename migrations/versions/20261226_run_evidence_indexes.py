"""Add partial indexes for Control Plane run evidence reads."""

import sqlalchemy as sa
from alembic import op

revision = "20261226_run_evidence_indexes"
down_revision = "20261225_sync_projection_target"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_control_approvals_run_id", "control_plane_approval_requests"),
    ("ix_control_budget_usage_run_id", "control_plane_budget_usage"),
    ("ix_control_audit_run_id", "control_plane_audit_events"),
)


def upgrade() -> None:
    predicate = sa.text("run_id IS NOT NULL")
    for index_name, table_name in _INDEXES:
        op.create_index(
            index_name,
            table_name,
            ["run_id"],
            postgresql_where=predicate,
            sqlite_where=predicate,
        )


def downgrade() -> None:
    for index_name, table_name in reversed(_INDEXES):
        op.drop_index(index_name, table_name=table_name)
