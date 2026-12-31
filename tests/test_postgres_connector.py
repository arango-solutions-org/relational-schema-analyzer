"""Postgres connector introspection — assembly logic via a scripted fake cursor.

Validates that the enriched catalog queries are assembled into the model correctly
(columns/comments/defaults/ordinal, PK/UNIQUE/FK, FK cardinality hint, views,
provenance). The *live* SQL itself is exercised by the Docker integration workflow
(`integration.yml`); here we drive a fake psycopg so it runs with no database.
"""

from __future__ import annotations

import pytest

from relational_schema_analyzer.connectors import postgres as pg
from tests import _conformance as conf

# Per-table scripted result sets (dict rows, matching row_factory=dict_row).
_COLUMNS = {
    "users": [
        {"column_name": "id", "data_type": "integer", "is_nullable": "NO",
         "column_default": None, "ordinal_position": 1},
        {"column_name": "email", "data_type": "character varying", "is_nullable": "NO",
         "column_default": None, "ordinal_position": 2},
        {"column_name": "status", "data_type": "character varying", "is_nullable": "YES",
         "column_default": "'active'::text", "ordinal_position": 3},
        {"column_name": "created_at", "data_type": "timestamp without time zone",
         "is_nullable": "YES", "column_default": None, "ordinal_position": 4},
    ],
    "orders": [
        {"column_name": "id", "data_type": "integer", "is_nullable": "NO",
         "column_default": None, "ordinal_position": 1},
        {"column_name": "user_id", "data_type": "integer", "is_nullable": "NO",
         "column_default": None, "ordinal_position": 2},
        {"column_name": "total", "data_type": "numeric", "is_nullable": "YES",
         "column_default": None, "ordinal_position": 3},
    ],
    "active_users": [
        {"column_name": "id", "data_type": "integer", "is_nullable": "YES",
         "column_default": None, "ordinal_position": 1},
    ],
}
_COMMENTS = {"users": [{"column_name": "email", "comment": "contact email"}]}
_PKS = {
    "users": [{"constraint_name": "users_pkey", "column_name": "id"}],
    "orders": [{"constraint_name": "orders_pkey", "column_name": "id"}],
}
_UNIQUES = {"users": [{"constraint_name": "users_email_key", "column_name": "email"}]}
# Unique indexes backing no constraint (pg_index query). Empty for the canonical
# shop; individual tests patch it to exercise merge/dedupe.
_UNIQUE_INDEXES: dict[str, list[dict]] = {}
# CHECK constraints (pg_constraint contype='c'); patched per test.
_CHECKS: dict[str, list[dict]] = {}
_FKS = {
    "orders": [{"column_name": "user_id", "foreign_table_name": "users",
                "foreign_column_name": "id", "constraint_name": "orders_user_id_fkey"}],
}


def _resolve(sql: str, params: tuple):
    s = " ".join(sql.split())
    table = params[1] if len(params) >= 2 else None
    if "current_database()" in s:
        return [{"db": "shop", "ver": "16.1"}]
    if "pg_inherits" in s:
        return []
    if "relkind IN" in s:
        return [
            {"table_name": "users", "relkind": "r", "comment": "people"},
            {"table_name": "orders", "relkind": "r", "comment": None},
            {"table_name": "active_users", "relkind": "v", "comment": None},
        ]
    if "information_schema.columns" in s:
        return list(_COLUMNS.get(table, []))
    if "col_description" in s:
        return list(_COMMENTS.get(table, []))
    if "c.contype = %s" in s:
        contype, _, table = params
        return list({"p": _PKS, "u": _UNIQUES}[contype].get(table, []))
    if "pg_index" in s:
        return list(_UNIQUE_INDEXES.get(table, []))
    if "c.contype = 'f'" in s:
        return list(_FKS.get(table, []))
    if "c.contype = 'c'" in s:
        return list(_CHECKS.get(table, []))
    return []


class _FakeCursor:
    def __init__(self):
        self._rows: list = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._rows = _resolve(sql, params or ())

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class _FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _FakeCursor()

    def close(self):
        pass


class _FakePsycopg:
    def connect(self, *a, **k):
        return _FakeConn()


@pytest.fixture
def pg_shop(monkeypatch):
    monkeypatch.setattr(pg, "psycopg", _FakePsycopg())
    return pg.PostgresConnector("postgresql://u:p@h/shop").get_schema()


def test_postgres_full_conformance(pg_shop):
    caps = {
        conf.ORDINAL, conf.DEFAULTS, conf.COMMENTS, conf.UNIQUE,
        conf.FOREIGN_KEYS, conf.VIEWS, conf.PROVENANCE_VERSION,
    }
    conf.assert_shop_conformance(pg_shop, dialect="postgresql", capabilities=caps)


def test_provenance(pg_shop):
    assert pg_shop.source.dialect == "postgresql"
    assert pg_shop.source.server_version == "16.1"
    assert pg_shop.source.database == "shop"


def test_enrichment_details(pg_shop):
    users = conf._find_table(pg_shop, "users")
    assert users.comment == "people"
    assert conf._find_col(users, "email").comment == "contact email"
    assert conf._find_col(users, "status").default == "'active'::text"
    assert conf._find_col(users, "email").is_unique is True
    assert conf._find_table(pg_shop, "active_users").is_view is True
    orders = conf._find_table(pg_shop, "orders")
    assert orders.foreign_keys[0].is_unique is False


def test_unique_indexes_become_candidate_keys_once(monkeypatch):
    """A unique index with no constraint is a key; one duplicating a constraint is not
    counted twice. Which indexes qualify (no partial/expression/INCLUDE/invalid) is
    decided in SQL and verified live in tests/integration/test_unique_indexes_live.py."""
    monkeypatch.setattr(pg, "psycopg", _FakePsycopg())
    monkeypatch.setitem(
        _UNIQUE_INDEXES,
        "users",
        [
            {"index_name": "users_status_created_uq", "column_name": "status", "ord": 1},
            {"index_name": "users_status_created_uq", "column_name": "created_at", "ord": 2},
            {"index_name": "users_email_dup", "column_name": "email", "ord": 1},
        ],
    )
    users = pg.PostgresConnector("postgresql://u:p@h/shop").get_schema().tables["users"]

    assert users.unique_constraints == [["email"], ["status", "created_at"]]
    # Composite members are not single-column keys.
    assert {c.name for c in users.columns if c.is_unique} == {"id", "email"}


def test_a_key_with_a_column_the_login_is_not_shown_is_left_out(monkeypatch):
    # pg_constraint names the whole key; information_schema.columns lists only the columns
    # the login has some right on.
    monkeypatch.setattr(pg, "psycopg", _FakePsycopg())
    hidden = {"column_name": "tenant"}
    monkeypatch.setitem(_PKS, "users", [{"constraint_name": "users_pkey", **c}
                                        for c in ({"column_name": "id"}, hidden)])
    monkeypatch.setitem(_UNIQUES, "users", [
        {"constraint_name": "users_tenant_email_key", **c}
        for c in (hidden, {"column_name": "email"})
    ] + _UNIQUES["users"])
    users = pg.PostgresConnector("postgresql://u:p@h/shop").get_schema().tables["users"]
    assert users.primary_key == []
    assert users.unique_constraints == [["email"]]
    assert {c.name for c in users.columns if c.is_primary_key or c.is_unique} == {"email"}


def test_merge_unique_sets_never_repeats_the_primary_key():
    # A CREATE UNIQUE INDEX on the PK columns is not a second candidate key;
    # an index on a new column set is, once; declared constraints keep their order.
    from relational_schema_analyzer.connectors.base import merge_unique_sets

    merged = merge_unique_sets(
        [["code"]],
        [["id"], ["code"], ["region", "ext"], ["ext", "region"]],
        ["id"],
    )
    assert merged == [["code"], ["region", "ext"]]


def test_check_constraints_carry_their_enumerated_values(monkeypatch):
    """The definitions are verbatim ``pg_get_constraintdef`` output from Postgres 16."""
    monkeypatch.setattr(pg, "psycopg", _FakePsycopg())
    monkeypatch.setitem(
        _CHECKS,
        "users",
        [
            {
                "name": "users_status_check",
                "definition": "CHECK (((status)::text = ANY ((ARRAY['active'::character "
                "varying, 'closed'::character varying])::text[])))",
                "columns": ["status"],
            },
            {
                "name": "users_status_check1",
                "definition": "CHECK ((status = ANY (ARRAY['a'::text, 'b'::text]))) NOT VALID",
                "columns": ["status"],
            },
            {
                "name": "users_id_check",
                "definition": "CHECK (((id >= 1) AND (id <= 5)))",
                "columns": ["id"],
            },
        ],
    )
    users = pg.PostgresConnector("postgresql://u:p@h/shop").get_schema().tables["users"]
    by_name = {c.name: c for c in users.check_constraints}

    status = by_name["users_status_check"]
    assert status.enum_values == ["active", "closed"]
    assert status.columns == ["status"]
    assert status.expression.startswith("CHECK (((status)::text = ANY")  # raw, unchanged
    # NOT VALID: existing rows were never checked, so the list is not a guarantee.
    assert by_name["users_status_check1"].enum_values is None
    assert by_name["users_id_check"].enum_values is None
