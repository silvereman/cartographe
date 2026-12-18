"""Additive schema sync run at startup — a stopgap until Alembic (docs/ROADMAP.md).

`Base.metadata.create_all` creates MISSING TABLES but never alters existing ones, so new columns
on already-created tables (crawls.job_id, diffs.summary, state_contents.last_verified_at, the new
heartbeats columns) would be absent in a prod DB that predates them, and every affected write would
500. This module adds them idempotently with `ADD COLUMN IF NOT EXISTS`, so a plain `railway up`
deploy migrates the schema forward with no manual SQL.

Deliberately additive-only: it never drops or retypes a column (that needs a real migration and a
review). Postgres-specific (`IF NOT EXISTS`), which is our only backend.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

# (table, column, DDL type + default) — every column added since the initial schema. Adding a new
# column to a model? Add it here too, or a pre-existing prod table won't get it.
_ADDITIVE_COLUMNS: list[tuple[str, str, str]] = [
    ("crawls", "job_id", "BIGINT"),
    ("diffs", "summary", "TEXT"),
    ("state_contents", "last_verified_at", "TIMESTAMPTZ DEFAULT now()"),
    ("heartbeats", "job_id", "BIGINT"),
    ("heartbeats", "device_id", "BIGINT"),
]


def sync_additive_columns(engine: Engine) -> None:
    """Add any missing columns listed above. Idempotent; safe to run on every boot."""
    with engine.begin() as conn:
        for table, column, ddl in _ADDITIVE_COLUMNS:
            conn.execute(text(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}'))
        # crawls.job_id also needs to be nullable-droppable of any old NOT NULL — it's added
        # nullable above, so nothing more is required. FKs on the new columns are intentionally
        # omitted: the app enforces the relationships, and adding a FK to a huge existing table
        # can lock it. The new *tables* get their FKs from create_all.
    _fix_entry_point_cascades(engine)


def _fix_entry_point_cascades(engine: Engine) -> None:
    """Ensure entry_points' FKs are ON DELETE CASCADE (idempotent).

    The table was first shipped without CASCADE on the alias self-FK, so a prod DB created by that
    build blocks a network delete (the self-FK holds the alias->canonical reference). We can't add
    CASCADE to an existing FK in place, so drop-and-recreate both FKs with the right rule.
    entry_points is tiny (a few roots per network), so the brief lock is negligible. Only runs if
    the table exists; wrapped so a missing constraint (fresh DB) is a no-op, not a boot failure.
    """
    stmts = [
        # network_id -> networks(id) ON DELETE CASCADE
        "ALTER TABLE entry_points DROP CONSTRAINT IF EXISTS entry_points_network_id_fkey",
        "ALTER TABLE entry_points ADD CONSTRAINT entry_points_network_id_fkey "
        "FOREIGN KEY (network_id) REFERENCES networks(id) ON DELETE CASCADE",
        # alias_of -> entry_points(id) ON DELETE CASCADE (the self-FK)
        "ALTER TABLE entry_points DROP CONSTRAINT IF EXISTS fk_entry_points_alias_of",
        "ALTER TABLE entry_points ADD CONSTRAINT fk_entry_points_alias_of "
        "FOREIGN KEY (alias_of) REFERENCES entry_points(id) ON DELETE CASCADE",
    ]
    with engine.begin() as conn:
        # Skip if the table doesn't exist yet (create_all runs first, so it will — but be safe).
        exists = conn.execute(
            text("SELECT to_regclass('public.entry_points')")
        ).scalar()
        if exists is None:
            return
        for stmt in stmts:
            conn.execute(text(stmt))
