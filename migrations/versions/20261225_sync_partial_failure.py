"""Allow partial failures in the Sync operation log."""

from alembic import op

revision = "20261225_sync_partial_failure"
down_revision = "20261003_heartbeat_approval"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_sync_status", "sync_agent_logs", type_="check")
    op.create_check_constraint(
        "ck_sync_status",
        "sync_agent_logs",
        "status IN ('started', 'completed', 'partial_failure', 'failed')",
    )


def downgrade() -> None:
    op.execute("UPDATE sync_agent_logs SET status = 'failed' WHERE status = 'partial_failure'")
    op.drop_constraint("ck_sync_status", "sync_agent_logs", type_="check")
    op.create_check_constraint(
        "ck_sync_status", "sync_agent_logs", "status IN ('started', 'completed', 'failed')",
    )
