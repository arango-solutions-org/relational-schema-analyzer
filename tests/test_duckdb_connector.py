"""DuckDB connector conformance (embedded, always-on CI).

DuckDB is server-less and fully featured, so it exercises the *entire* conformance
capability set — views, comments, defaults, ordinals, unique constraints, and
foreign keys — against a real engine with no Docker. Its FK-resolution via
``information_schema`` is the same pattern the other RDBMS connectors use.
"""

from __future__ import annotations

import sys

import pytest

from tests import _conformance as conf

duckdb = pytest.importorskip("duckdb")

from relational_schema_analyzer import create_connector  # noqa: E402
from relational_schema_analyzer.connectors.duckdb_source import DuckDbConnector  # noqa: E402

_DDL = [
    "CREATE TABLE users ("
    " id INTEGER PRIMARY KEY,"
    " email VARCHAR NOT NULL UNIQUE,"
    " status VARCHAR DEFAULT 'active',"
    " created_at TIMESTAMP)",
    "CREATE TABLE orders ("
    " id INTEGER PRIMARY KEY,"
    " user_id INTEGER NOT NULL REFERENCES users(id),"
    " total DECIMAL(10,2))",
    "CREATE VIEW active_users AS SELECT id FROM users",
    "COMMENT ON TABLE users IS 'people'",
    "COMMENT ON COLUMN users.email IS 'contact email'",
]

_FULL_CAPABILITIES = {
    conf.ORDINAL,
    conf.DEFAULTS,
    conf.COMMENTS,
    conf.UNIQUE,
    conf.FOREIGN_KEYS,
    conf.VIEWS,
    conf.PROVENANCE_VERSION,
}


@pytest.fixture
def duckdb_shop(tmp_path):
    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    for stmt in _DDL:
        con.execute(stmt)
    con.close()
    return create_connector("duckdb", path).get_schema()


def test_duckdb_full_conformance(duckdb_shop):
    conf.assert_shop_conformance(
        duckdb_shop, dialect="duckdb", capabilities=_FULL_CAPABILITIES
    )


def test_provenance(duckdb_shop):
    assert duckdb_shop.source.dialect == "duckdb"
    assert duckdb_shop.source.server_version
    assert duckdb_shop.source.namespace == "main"


def test_view_flagged(duckdb_shop):
    assert conf._find_table(duckdb_shop, "active_users").is_view is True


def test_unique_and_fk_cardinality(duckdb_shop):
    users = conf._find_table(duckdb_shop, "users")
    assert conf._find_col(users, "email").is_unique is True
    orders = conf._find_table(duckdb_shop, "orders")
    assert orders.foreign_keys[0].is_unique is False  # many:1


def test_missing_driver_surfaces_install_hint(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "duckdb", None)
    conn = DuckDbConnector(str(tmp_path / "x.duckdb"))
    with pytest.raises(ImportError, match="relational-schema-analyzer\\[duckdb\\]"):
        conn.get_schema()


def test_public_schema_folds_to_main(tmp_path):
    conn = DuckDbConnector(str(tmp_path / "x.duckdb"), schema_name="public")
    assert conn.schema_name == "main"


# ---------------------------------------------------------------------------
# Bulk reads (DuckDbSession)
# ---------------------------------------------------------------------------


def _make_rows_db(tmp_path) -> str:
    path = str(tmp_path / "rows.duckdb")
    conn = duckdb.connect(path)
    for stmt in _DDL + [
        "INSERT INTO users VALUES"
        " (1, 'a@x.io', 'active', '2026-01-01'),"
        " (2, 'b@x.io', NULL, '2026-02-01'),"
        " (3, 'c@x.io', 'closed', '2026-03-01')",
        'CREATE TABLE "odd ""name""" (v INTEGER)',
        'INSERT INTO "odd ""name""" VALUES (7)',
    ]:
        conn.execute(stmt)
    conn.close()
    return path


def test_duckdb_can_be_bulk_read(tmp_path):
    from relational_schema_analyzer.connectors.base import supports_bulk_read

    connector = DuckDbConnector(_make_rows_db(tmp_path))
    assert supports_bulk_read(connector)
    with connector.open_session() as session:
        assert session.count_rows("users") == 3
        assert (
            session.count_rows("users", since_column="created_at", since_value="2026-02-01")
            == 2
        )
        rows = list(session.stream_rows("users", batch_size=2))
        assert [r["email"] for r in rows] == ["a@x.io", "b@x.io", "c@x.io"]
        assert rows[1]["status"] is None
        assert list(session.stream_rows('odd "name"')) == [{"v": 7}]


def test_duckdb_session_reads_the_connectors_schema(tmp_path):
    path = str(tmp_path / "s.duckdb")
    conn = duckdb.connect(path)
    conn.execute("CREATE SCHEMA sales")
    conn.execute("CREATE TABLE sales.t (v INTEGER)")
    conn.execute("INSERT INTO sales.t VALUES (1), (2)")
    conn.execute("CREATE TABLE main.t (v INTEGER)")
    conn.close()
    with DuckDbConnector(path, schema_name="sales").open_session() as session:
        assert session.count_rows("t") == 2
    with DuckDbConnector(path).open_session() as session:
        assert session.count_rows("t") == 0


def test_duckdb_session_cannot_write(tmp_path):
    with DuckDbConnector(_make_rows_db(tmp_path)).open_session() as session:
        with pytest.raises(duckdb.Error):
            session.connection.execute("DELETE FROM users")


def test_duckdb_since_value_is_bound_not_spliced(tmp_path):
    with DuckDbConnector(_make_rows_db(tmp_path)).open_session() as session:
        # Spliced into the SQL, the OR would match all 3 rows; bound, it is compared as text.
        hostile = "b' OR 1=1 --"
        assert session.count_rows("users", since_column="email", since_value=hostile) == 2


def test_duckdb_dump_table_to_csv(tmp_path):
    with DuckDbConnector(_make_rows_db(tmp_path)).open_session() as session:
        out = tmp_path / "out" / "users.csv"
        assert session.dump_table_to_csv("users", out) == 3
        lines = out.read_text().splitlines()
        assert lines[0] == "id,email,status,created_at"
        assert lines[2].startswith("2,b@x.io,,2026-02-01")
        assert session.dump_table_to_csv("users", tmp_path / "n.csv", header=False) == 3
