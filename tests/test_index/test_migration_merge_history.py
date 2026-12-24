"""Tests for the merge_history keeper-snapshot columns migration."""

from __future__ import annotations


def test_migration_adds_the_keeper_columns_and_leaves_existing_rows_null(tmp_path):
    from ormah.index.db import Database

    db = Database(tmp_path / "legacy.db")
    try:
        with db.transaction() as conn:
            conn.execute(
                "CREATE TABLE merge_history (id TEXT PRIMARY KEY, proposal_id TEXT, "
                "kept_node_id TEXT NOT NULL, removed_node_id TEXT NOT NULL, "
                "removed_node_snapshot TEXT NOT NULL, original_edges TEXT NOT NULL, "
                "merged_at TEXT NOT NULL, undone_at TEXT)"
            )
            conn.execute(
                "INSERT INTO merge_history (id, kept_node_id, removed_node_id, "
                "removed_node_snapshot, original_edges, merged_at) "
                "VALUES ('m', 'k', 'r', '{}', '[]', '2026-01-01')"
            )

        db.init_schema()
        db.init_schema()  # a second start must not raise 'duplicate column'

        row = db.conn.execute(
            "SELECT remapped_edges, kept_node_snapshot, kept_node_merged FROM merge_history"
        ).fetchone()
        assert tuple(row) == (None, None, None)
    finally:
        db.close()


def test_migration_adds_the_neighbour_connections_column(tmp_path):
    from ormah.index.db import Database

    db = Database(tmp_path / "before.db")
    try:
        db.init_schema()
        with db.transaction() as conn:
            conn.execute("ALTER TABLE merge_history DROP COLUMN neighbour_connections")
            conn.execute(
                "INSERT INTO merge_history (id, kept_node_id, removed_node_id, "
                "removed_node_snapshot, original_edges, merged_at) "
                "VALUES ('m', 'k', 'r', '{}', '[]', '2026-01-01')"
            )

        db.init_schema()

        row = db.conn.execute("SELECT neighbour_connections FROM merge_history").fetchone()
        assert tuple(row) == (None,)
    finally:
        db.close()
