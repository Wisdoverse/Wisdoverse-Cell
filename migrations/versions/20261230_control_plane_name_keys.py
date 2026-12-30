"""Store complete case-folded company template name keys."""

import sqlalchemy as sa
from alembic import op

from migrations.downgrade import prepare_downgrade

revision = "20261230_control_plane_name_keys"
down_revision = "20261226_budget_holds"
branch_labels = None
depends_on = None

_TABLE = "control_plane_company_template_names"
_COLUMN = "normalized_name"
_OLD_WIDTH = 256


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.alter_column(_TABLE, _COLUMN, existing_type=sa.String(_OLD_WIDTH), type_=sa.String())


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    prepare_downgrade(op, (_TABLE,), offline_sql=True)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM {_TABLE}
                WHERE pg_catalog.char_length({_COLUMN}) > {_OLD_WIDTH}
            ) THEN
                RAISE EXCEPTION 'Cannot narrow company template name keys longer than 256 characters';
            END IF;
        END
        $$;
    """)
    op.alter_column(_TABLE, _COLUMN, existing_type=sa.String(), type_=sa.String(_OLD_WIDTH))
