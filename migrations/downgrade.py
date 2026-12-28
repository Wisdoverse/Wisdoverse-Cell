"""Protect durable rows and fields before a shared migration removes them."""

from alembic.operations import Operations


def prepare_downgrade(
    op: Operations,
    tables: tuple[str, ...],
    *,
    sqlite_write_column: str | None = None,
    offline_sql: bool = False,
) -> None:
    context = op.get_context()
    postgresql = context.dialect.name == "postgresql"
    if context.as_sql and not (postgresql and offline_sql):
        raise RuntimeError("Run this downgrade online to check durable data.")

    if postgresql:
        op.execute("""
            DO $$
            BEGIN
                IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
                    RAISE EXCEPTION 'This downgrade requires READ COMMITTED isolation.';
                END IF;
            END
            $$;
        """)
        # The revision supplies static table and column names.
        names = ", ".join(f"'{table}'" for table in tables)
        scope_check = f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM pg_catalog.unnest(ARRAY[{names}]) AS target(name)
                    WHERE pg_catalog.to_regclass(name) IS NULL
                       OR pg_catalog.to_regclass(name) IS DISTINCT FROM
                          pg_catalog.to_regclass(
                              pg_catalog.quote_ident(pg_catalog.current_schema()) || '.' ||
                              pg_catalog.quote_ident(name)
                          )
                ) THEN
                    RAISE EXCEPTION 'Downgrade tables must belong to the current schema.';
                END IF;
            END
            $$;
        """
        op.execute(scope_check)
        quoted_tables = ", ".join(f'"{table}"' for table in tables)
        op.execute(f"LOCK TABLE {quoted_tables} IN ACCESS EXCLUSIVE MODE")
        # Check again in case a table changed before the lock took effect.
        op.execute(scope_check)
    elif context.dialect.name == "sqlite" and sqlite_write_column is not None:
        # Enter a write transaction before reading protected data.
        column = f'"{sqlite_write_column}"'
        op.execute(f'UPDATE "{tables[0]}" SET {column} = {column} WHERE 1 = 0')
