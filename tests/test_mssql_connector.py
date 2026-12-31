from __future__ import annotations

import sys
import types

import pytest

from relational_schema_analyzer.connectors.mssql import SQLServerConnector, _parse_mssql_url

# ── URL parsing ──────────────────────────────────────────────────────────


class TestParseMssqlUrl:
    def test_full_url_parses_every_field(self):
        kw = _parse_mssql_url("mssql://svc:hunter2@db.host:1444/shop")
        assert kw["user"] == "svc"
        assert kw["password"] == "hunter2"
        assert kw["server"] == "db.host"
        assert kw["port"] == 1444
        assert kw["database"] == "shop"

    def test_default_port_is_1433(self):
        assert _parse_mssql_url("mssql://u:p@h/db")["port"] == 1433

    def test_sqlserver_scheme_accepted(self):
        assert _parse_mssql_url("sqlserver://u:p@h/db")["database"] == "db"

    def test_driver_suffix_scheme_tolerated(self):
        assert _parse_mssql_url("mssql+pymssql://u:p@h/db")["server"] == "h"

    def test_percent_encoded_password_is_decoded(self):
        assert _parse_mssql_url("mssql://u:a%40b%2Fc@h/db")["password"] == "a@b/c"

    def test_wrong_scheme_rejected(self):
        with pytest.raises(ValueError, match="mssql:// or sqlserver://"):
            _parse_mssql_url("postgresql://u:p@h/db")

    def test_missing_database_rejected(self):
        with pytest.raises(ValueError, match="database"):
            _parse_mssql_url("mssql://u:p@h")

    def test_missing_user_rejected(self):
        with pytest.raises(ValueError, match="user and host"):
            _parse_mssql_url("mssql://:p@h/db")

    def test_blank_rejected(self):
        with pytest.raises(ValueError):
            _parse_mssql_url("")


class TestSqlServerConnectorInit:
    def test_schema_defaults_to_dbo(self):
        conn = SQLServerConnector("mssql://u:p@h/shop")
        assert conn.schema_name == "dbo"
        assert conn._database == "shop"

    def test_public_sentinel_folds_to_dbo(self):
        # `source snapshot` passes the PG default "public"; SQL Server uses dbo.
        assert SQLServerConnector("mssql://u:p@h/shop", schema_name="public").schema_name == "dbo"

    def test_explicit_schema_is_kept(self):
        assert SQLServerConnector("mssql://u:p@h/shop", schema_name="sales").schema_name == "sales"


# ── Fake pymssql driver ──────────────────────────────────────────────────


class _FakeCursor:
    def __init__(self, db: dict, as_dict: bool = False) -> None:
        self._db = db
        self._as_dict = as_dict
        self._rows: list = []
        self.description = None

    def execute(self, sql, params=None):
        s = " ".join(sql.upper().split())
        if "INFORMATION_SCHEMA.TABLES" in s:
            self._rows = [{"TABLE_NAME": t} for t in self._db["tables"]]
        elif "INFORMATION_SCHEMA.COLUMNS" in s:
            self._rows = self._db["columns"][params[1]]
        elif "PRIMARY KEY" in s:
            self._rows = [{"COLUMN_NAME": c} for c in self._db["pks"].get(params[1], [])]
        elif "SYS.FOREIGN_KEYS" in s:
            self._rows = self._db["fks"].get(params[1], [])
        elif "COUNT(*)" in s:
            self._rows = [(self._db.get("count", 0),)]
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class _FakeConnection:
    def __init__(self, db: dict) -> None:
        self._db = db
        self.closed = False

    def cursor(self, as_dict: bool = False):
        return _FakeCursor(self._db, as_dict=as_dict)

    def close(self):
        self.closed = True


def _install_fake_pymssql(monkeypatch, connect_fn):
    mod = types.ModuleType("pymssql")
    mod.connect = connect_fn
    monkeypatch.setitem(sys.modules, "pymssql", mod)


def _sample_db() -> dict:
    return {
        "tables": ["users", "orders", "order_items"],
        "columns": {
            "users": [
                {"COLUMN_NAME": "id", "DATA_TYPE": "INT", "IS_NULLABLE": "NO"},
                {"COLUMN_NAME": "name", "DATA_TYPE": "NVARCHAR", "IS_NULLABLE": "YES"},
                {"COLUMN_NAME": "is_active", "DATA_TYPE": "BIT", "IS_NULLABLE": "NO"},
            ],
            "orders": [
                {"COLUMN_NAME": "order_id", "DATA_TYPE": "bigint", "IS_NULLABLE": "NO"},
                {"COLUMN_NAME": "user_id", "DATA_TYPE": "int", "IS_NULLABLE": "NO"},
            ],
            "order_items": [
                {"COLUMN_NAME": "order_id", "DATA_TYPE": "bigint", "IS_NULLABLE": "NO"},
                {"COLUMN_NAME": "product_id", "DATA_TYPE": "int", "IS_NULLABLE": "NO"},
            ],
        },
        "pks": {
            "users": ["id"],
            "orders": ["order_id"],
            "order_items": ["order_id", "product_id"],
        },
        "fks": {
            "orders": [
                {
                    "constraint_name": "fk_orders_user",
                    "column_name": "user_id",
                    "foreign_table_name": "users",
                    "foreign_column_name": "id",
                },
            ],
        },
    }


class TestIntrospection:
    def test_get_schema_tables_columns_pks(self, monkeypatch):
        captured = {}

        def fake_connect(**kwargs):
            captured.update(kwargs)
            return _FakeConnection(_sample_db())

        _install_fake_pymssql(monkeypatch, fake_connect)
        schema = SQLServerConnector("mssql://svc:x@h:1433/shop").get_schema()

        assert set(schema.tables) == {"users", "orders", "order_items"}
        users = schema.tables["users"]
        assert users.primary_key == ["id"]
        assert next(c for c in users.columns if c.name == "name").data_type == "nvarchar"
        assert captured["database"] == "shop"
        assert captured["server"] == "h"

    def test_bit_is_translated_to_boolean(self, monkeypatch):
        _install_fake_pymssql(monkeypatch, lambda **kw: _FakeConnection(_sample_db()))
        schema = SQLServerConnector("mssql://u:p@h/shop").get_schema()
        is_active = next(c for c in schema.tables["users"].columns if c.name == "is_active")
        assert is_active.data_type == "boolean"

    def test_composite_pk_order_preserved(self, monkeypatch):
        _install_fake_pymssql(monkeypatch, lambda **kw: _FakeConnection(_sample_db()))
        schema = SQLServerConnector("mssql://u:p@h/shop").get_schema()
        assert schema.tables["order_items"].primary_key == ["order_id", "product_id"]

    def test_foreign_key_grouped(self, monkeypatch):
        _install_fake_pymssql(monkeypatch, lambda **kw: _FakeConnection(_sample_db()))
        schema = SQLServerConnector("mssql://u:p@h/shop").get_schema()
        fks = schema.tables["orders"].foreign_keys
        assert len(fks) == 1
        assert fks[0].columns == ["user_id"]
        assert fks[0].foreign_table == "users"
        assert fks[0].foreign_columns == ["id"]


class TestSession:
    def test_count_rows(self, monkeypatch):
        db = _sample_db()
        db["count"] = 7
        _install_fake_pymssql(monkeypatch, lambda **kw: _FakeConnection(db))
        session = SQLServerConnector("mssql://u:p@h/shop").open_session()
        assert session.count_rows("users") == 7
        session.close()

    def test_qualified_uses_brackets(self, monkeypatch):
        _install_fake_pymssql(monkeypatch, lambda **kw: _FakeConnection(_sample_db()))
        session = SQLServerConnector("mssql://u:p@h/shop", schema_name="sales").open_session()
        assert session._qualified("users") == "[sales].[users]"


# ── Enrichment conformance (scripted fake cursor, full capability set) ────

from tests import _conformance as conf  # noqa: E402


def _scol(name, dtype, nullable, default, ordinal):
    return {
        "COLUMN_NAME": name, "DATA_TYPE": dtype, "IS_NULLABLE": nullable,
        "COLUMN_DEFAULT": default, "ORDINAL_POSITION": ordinal,
    }


# Unique indexes backing no constraint (sys.indexes query); patched per test.
_MSSQL_UNIQUE_INDEXES: dict[str, list[dict]] = {}


# CHECK rows per table (sys.check_constraints); patched per test.
_MSSQL_CHECKS: dict[str, list[dict]] = {}


# What the login may not read (one row per hidden definition); patched per test.
_MSSQL_HIDDEN: list[dict] = []


def _mssql_resolve(sql: str, params: tuple):
    s = " ".join(sql.upper().split())
    if "OBJECT_DEFINITION(" in s:
        return list(_MSSQL_HIDDEN)
    table = params[1] if len(params) >= 2 else None
    if "SERVERPROPERTY" in s:
        return [{"ver": "16.0.1000", "db": "shop"}]
    if "INFORMATION_SCHEMA.TABLES" in s:
        return [
            {"TABLE_NAME": "users", "TABLE_TYPE": "BASE TABLE"},
            {"TABLE_NAME": "orders", "TABLE_TYPE": "BASE TABLE"},
            {"TABLE_NAME": "active_users", "TABLE_TYPE": "VIEW"},
        ]
    if "INFORMATION_SCHEMA.COLUMNS" in s:
        return {
            "users": [
                _scol("id", "int", "NO", None, 1),
                _scol("email", "varchar", "NO", None, 2),
                _scol("status", "varchar", "YES", "('active')", 3),
                _scol("created_at", "datetime2", "YES", None, 4),
            ],
            "orders": [
                _scol("id", "int", "NO", None, 1),
                _scol("user_id", "int", "NO", None, 2),
                _scol("total", "decimal", "YES", None, 3),
            ],
            "active_users": [_scol("id", "int", "YES", None, 1)],
        }.get(table, [])
    if "'PRIMARY KEY'" in s:
        return [{"COLUMN_NAME": "id"}] if table in ("users", "orders") else []
    if "'UNIQUE'" in s:
        if table == "users":
            return [{"CONSTRAINT_NAME": "email_uq", "COLUMN_NAME": "email",
                     "ORDINAL_POSITION": 1}]
        return []
    if "SYS.INDEXES" in s:
        return list(_MSSQL_UNIQUE_INDEXES.get(table, []))
    if "SYS.CHECK_CONSTRAINTS" in s:
        return list(_MSSQL_CHECKS.get(table, []))
    if "MINOR_ID = 0" in s:
        return [{"comment": "people"}] if table == "users" else []
    if "MINOR_ID > 0" in s:
        return ([{"column_name": "email", "comment": "contact email"}]
                if table == "users" else [])
    if "SYS.FOREIGN_KEYS" in s:
        if table == "orders":
            return [{"constraint_name": "fk_orders_user", "column_name": "user_id",
                     "foreign_table_name": "users", "foreign_column_name": "id"}]
        return []
    return []


class _EnrichedCursor:
    def __init__(self):
        self._rows: list = []

    def execute(self, sql, params=None):
        self._rows = _mssql_resolve(sql, params or ())

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class _EnrichedConn:
    def cursor(self, as_dict: bool = False):
        return _EnrichedCursor()

    def close(self):
        pass


class TestEnrichmentConformance:
    def test_full_conformance(self, monkeypatch):
        _install_fake_pymssql(monkeypatch, lambda **kw: _EnrichedConn())
        schema = SQLServerConnector("mssql://u:p@h/shop").get_schema()
        caps = {
            conf.ORDINAL, conf.DEFAULTS, conf.COMMENTS, conf.UNIQUE,
            conf.FOREIGN_KEYS, conf.VIEWS, conf.PROVENANCE_VERSION,
        }
        conf.assert_shop_conformance(schema, dialect="sqlserver", capabilities=caps)

    def test_details(self, monkeypatch):
        _install_fake_pymssql(monkeypatch, lambda **kw: _EnrichedConn())
        schema = SQLServerConnector("mssql://u:p@h/shop").get_schema()
        assert schema.source.server_version == "16.0.1000"
        users = conf._find_table(schema, "users")
        assert conf._find_col(users, "email").is_unique is True
        assert conf._find_col(users, "email").comment == "contact email"
        assert users.comment == "people"
        assert conf._find_table(schema, "active_users").is_view is True


def test_unique_indexes_become_candidate_keys_once(monkeypatch):
    _install_fake_pymssql(monkeypatch, lambda **kw: _EnrichedConn())
    monkeypatch.setitem(
        _MSSQL_UNIQUE_INDEXES,
        "users",
        [
            {"INDEX_NAME": "ix_status_created", "COLUMN_NAME": "status", "key_ordinal": 1},
            {"INDEX_NAME": "ix_status_created", "COLUMN_NAME": "created_at", "key_ordinal": 2},
            {"INDEX_NAME": "ix_email_dup", "COLUMN_NAME": "email", "key_ordinal": 1},
        ],
    )
    users = SQLServerConnector("mssql://u:p@h/shop").get_schema().tables["users"]

    assert users.unique_constraints == [["email"], ["status", "created_at"]]
    assert {c.name for c in users.columns if c.is_unique} == {"id", "email"}


def test_check_constraints_carry_their_enumerated_values(monkeypatch):
    """Definitions are verbatim ``sys.check_constraints.definition`` from SQL Server 2022,
    which rewrites ``IN ('active','closed')`` as a reversed ``OR`` chain."""
    def row(name, definition, column="status", disabled=False, untrusted=False):
        return {"name": name, "definition": definition, "column_name": column,
                "is_disabled": disabled, "is_not_trusted": untrusted}

    _install_fake_pymssql(monkeypatch, lambda **kw: _EnrichedConn())
    monkeypatch.setitem(_MSSQL_CHECKS, "users", [
        row("ck_status", "([status]='closed' OR [status]='active')"),
        # Table-level constraint: SQL Server reports no parent column for it.
        row("ck_table", "([status] IN ('a','b'))", column=None),
        row("ck_disabled", "([status]='x' OR [status]='y')", disabled=True, untrusted=True),
        row("ck_untrusted", "([status]='x' OR [status]='y')", untrusted=True),
        row("ck_range", "([id]>=(1) AND [id]<=(5))", column="id"),
    ])
    users = SQLServerConnector("mssql://u:p@h/shop").get_schema().tables["users"]
    checks = {c.name: c for c in users.check_constraints}

    assert checks["ck_status"].enum_values == ["closed", "active"]
    assert checks["ck_status"].expression == "([status]='closed' OR [status]='active')"
    assert checks["ck_table"].enum_values == ["a", "b"]
    assert checks["ck_table"].columns == ["status"]
    # Not enforced, or never checked against existing rows: no value guarantee.
    assert checks["ck_disabled"].enum_values is None
    assert checks["ck_untrusted"].enum_values is None
    assert checks["ck_range"].enum_values is None


def _warnings_from(monkeypatch, *, schema_name="dbo", connection=None):
    from relational_schema_analyzer.connectors import mssql

    seen: list[tuple[str, dict]] = []

    class _Log:
        def info(self, *_a, **_k):
            pass

        def warning(self, event, **fields):
            seen.append((event, fields))

    monkeypatch.setattr(mssql, "logger", _Log())
    _install_fake_pymssql(monkeypatch, lambda **kw: connection or _EnrichedConn())
    schema = SQLServerConnector("mssql://u:p@h/shop", schema_name=schema_name).get_schema()
    return seen, schema


def test_hidden_definitions_are_reported_once_with_the_grant(monkeypatch):
    monkeypatch.setattr(
        sys.modules[__name__],
        "_MSSQL_HIDDEN",
        [
            {"KIND": "check", "TABLE_NAME": "t1"},
            *({"KIND": "default", "TABLE_NAME": f"t{n}"} for n in range(7, 0, -1)),
        ],
    )
    seen, _ = _warnings_from(monkeypatch, schema_name="odd]name")
    assert [event for event, _ in seen] == ["mssql_definitions_hidden"]
    fields = seen[0][1]
    assert (fields["check_constraints"], fields["column_defaults"]) == (1, 7)
    assert (fields["table_count"], fields["tables"]) == (7, ["t1", "t2", "t3", "t4", "t5"])
    assert "GRANT VIEW DEFINITION ON SCHEMA::[odd]]name] TO <user>" in fields["hint"]


def test_no_warning_when_every_definition_is_readable(monkeypatch):
    assert _warnings_from(monkeypatch)[0] == []


def test_a_failed_permission_check_costs_a_warning_not_the_run(monkeypatch):
    class _Cursor(_EnrichedCursor):
        def execute(self, sql, params=None):
            if "OBJECT_DEFINITION(" in sql.upper():
                raise RuntimeError("no such function")
            super().execute(sql, params)

    class _Conn(_EnrichedConn):
        def cursor(self, as_dict: bool = False):
            return _Cursor()

    seen, schema = _warnings_from(monkeypatch, connection=_Conn())
    assert [event for event, _ in seen] == ["mssql_hidden_definitions_check_failed"]
    assert set(schema.tables) == {"users", "orders", "active_users"}
