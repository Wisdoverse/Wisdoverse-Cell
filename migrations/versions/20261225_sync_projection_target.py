"""Bind Bitable creation reservations to their intended table."""

import sqlalchemy as sa
from alembic import op

from migrations.downgrade import prepare_downgrade

revision = "20261225_sync_projection_target"
down_revision = "20261225_sync_partial_failure"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sync_agent_mappings", sa.Column("bitable_target", sa.String(length=64)))


def downgrade() -> None:
    prepare_downgrade(op, ("sync_agent_mappings",), offline_sql=True)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM sync_agent_mappings
                WHERE bitable_target IS NOT NULL AND feishu_record_id IS NULL
            ) THEN
                RAISE EXCEPTION 'Reconcile pending Bitable creations before downgrading Sync.';
            END IF;
        END
        $$;
    """)
    op.drop_column("sync_agent_mappings", "bitable_target")
