"""Upgrade path for databases created before the correction feature."""

from archive.db import _column_names, connect, init_db


def test_legacy_database_is_upgraded_in_place(tmp_path):
    import archive.db as dbmod

    path = tmp_path / "legacy.sqlite3"
    # Build a schema as it looked before corrections existed.
    legacy_schema = dbmod.SCHEMA.split("-- Re-splice corrections")[0]
    conn = connect(path)
    conn.executescript(legacy_schema)
    conn.execute(
        "INSERT INTO orders (order_no, film_no, created_at, row_count) "
        "VALUES ('O1', 'F', '2026-01-01T00:00:00+00:00', 1)"
    )
    assert "correction_id" not in _column_names(conn, "orders")
    conn.close()

    init_db(path)

    conn = connect(path)
    try:
        assert "correction_id" in _column_names(conn, "orders")
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {
            "corrections",
            "correction_segments",
            "correction_targets",
        } <= names
        # Existing rows survive the migration.
        assert conn.execute(
            "SELECT order_no FROM orders"
        ).fetchone()["order_no"] == "O1"
    finally:
        conn.close()

    # Re-running initialisation must stay idempotent.
    init_db(path)


def test_fresh_database_has_correction_tables(tmp_path):
    path = tmp_path / "fresh.sqlite3"
    init_db(path)
    conn = connect(path)
    try:
        assert "correction_id" in _column_names(conn, "orders")
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "corrections" in names
    finally:
        conn.close()
