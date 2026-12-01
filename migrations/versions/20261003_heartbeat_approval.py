"""Persist the authoritative heartbeat review for each role."""

import sqlalchemy as sa
from alembic import op

revision = "20261003_heartbeat_approval"
down_revision = "20261002_dev_native_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "control_plane_agent_roles",
        sa.Column(
            "heartbeat_approval_id",
            sa.String(48),
            sa.ForeignKey(
                "control_plane_approval_requests.approval_id",
                name="fk_control_role_heartbeat_approval",
            ),
        ),
    )
    # A claim binds its approval before the runner inserts the run in the same transaction.
    op.execute(
        "ALTER TABLE control_plane_approval_requests "
        "ALTER CONSTRAINT control_plane_approval_requests_run_id_fkey DEFERRABLE INITIALLY DEFERRED"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE control_plane_approval_requests "
        "ALTER CONSTRAINT control_plane_approval_requests_run_id_fkey NOT DEFERRABLE"
    )
    op.drop_constraint(
        "fk_control_role_heartbeat_approval", "control_plane_agent_roles", type_="foreignkey"
    )
    op.drop_column("control_plane_agent_roles", "heartbeat_approval_id")
