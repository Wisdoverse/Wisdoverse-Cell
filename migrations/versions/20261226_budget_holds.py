"""Add the Control Plane budget hold ledger."""

import sqlalchemy as sa
from alembic import op

revision = "20261226_budget_holds"
down_revision = "20261226_run_evidence_indexes"
branch_labels = None
depends_on = None

_TABLE = "control_plane_budget_holds"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("attempt_id", sa.String(64), primary_key=True),
        sa.Column(
            "company_id",
            sa.String(48),
            sa.ForeignKey("control_plane_companies.company_id"),
            nullable=False,
        ),
        sa.Column(
            "budget_id",
            sa.String(48),
            sa.ForeignKey("control_plane_budget_policies.budget_id"),
            nullable=False,
        ),
        sa.Column("estimated_cost_usd", sa.Float(), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("source_agent_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(48), sa.ForeignKey("control_plane_agent_runs.run_id")),
        sa.Column("trace_id", sa.String(96)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("terminal_at", sa.DateTime(timezone=True)),
        sa.Column("usage_id", sa.String(48), sa.ForeignKey("control_plane_budget_usage.usage_id")),
        sa.Column("operator_id", sa.String(128)),
        sa.Column("reason", sa.Text()),
        sa.Column("evidence_ref", sa.Text()),
        sa.UniqueConstraint("usage_id", name="uq_budget_hold_usage"),
        sa.CheckConstraint(
            "estimated_cost_usd >= 0 AND estimated_cost_usd <= 1.7976931348623157e308",
            name="ck_budget_hold_amount",
        ),
        sa.CheckConstraint(
            "(state = 'open' AND terminal_at IS NULL AND usage_id IS NULL AND operator_id IS NULL)"
            " OR (state = 'charged' AND terminal_at IS NOT NULL AND usage_id IS NOT NULL)"
            " OR (state = 'released' AND terminal_at IS NOT NULL AND usage_id IS NULL"
            " AND operator_id IS NOT NULL)",
            name="ck_budget_hold_state",
        ),
        sa.CheckConstraint(
            "(operator_id IS NULL AND reason IS NULL AND evidence_ref IS NULL)"
            " OR (operator_id IS NOT NULL AND reason IS NOT NULL AND evidence_ref IS NOT NULL)",
            name="ck_budget_hold_reconciliation",
        ),
    )
    predicate = sa.text("state = 'open'")
    op.create_index(
        "ix_budget_holds_open_policy",
        _TABLE,
        ["budget_id"],
        postgresql_where=predicate,
        sqlite_where=predicate,
    )
    op.create_index(
        "ix_budget_holds_open_company",
        _TABLE,
        ["company_id", "created_at", "attempt_id"],
        postgresql_where=predicate,
        sqlite_where=predicate,
    )


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
        op.execute(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM {_TABLE}) THEN
                    RAISE EXCEPTION 'Cannot remove the populated budget hold ledger';
                END IF;
            END
            $$;
            """
        )
    else:
        # Start a SQLite write transaction before checking for rows.
        op.execute(f"UPDATE {_TABLE} SET state = state WHERE 1 = 0")
        if op.get_bind().scalar(sa.text(f"SELECT 1 FROM {_TABLE} LIMIT 1")) is not None:
            raise RuntimeError("Cannot remove the populated budget hold ledger")
    op.drop_table(_TABLE)
