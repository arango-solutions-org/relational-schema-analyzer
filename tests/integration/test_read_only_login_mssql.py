"""Live SQL Server: a login with SELECT alone is told what it cannot read (#157).

Opt-in like the other live tests: ``RUN_INTEGRATION=1`` and ``RSA_MSSQL_DSN``, whose login
must be able to create a login and a schema.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import quote, urlparse

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="opt-in"),
]


@pytest.fixture()
def reader():
    """A throwaway schema: its name, the admin's DSN, a SELECT-only DSN and ``execute``."""
    dsn = os.environ.get("RSA_MSSQL_DSN")
    if not dsn:
        pytest.skip("RSA_MSSQL_DSN not set")
    pymssql = pytest.importorskip("pymssql")
    from relational_schema_analyzer.connectors.mssql import _parse_mssql_url

    name = f"rsa_reader_{uuid.uuid4().hex[:8]}"
    password = f"Pw-{uuid.uuid4()}"
    conn = pymssql.connect(**_parse_mssql_url(dsn), autocommit=True)
    run = conn.cursor().execute
    run(f"CREATE LOGIN {name} WITH PASSWORD = '{password}'")
    try:
        run(f"CREATE USER {name} FOR LOGIN {name}")
        run(f"CREATE SCHEMA {name}")
        run(
            f"CREATE TABLE {name}.orders (id INT PRIMARY KEY, note VARCHAR(9), "
            "status VARCHAR(10) NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'paid')), "
            "qty INT CHECK (qty > 0))"
        )
        # Nothing here is hidden: a column without a default is not a hidden default.
        run(f"CREATE TABLE {name}.plain (id INT PRIMARY KEY, note VARCHAR(9))")
        run(f"GRANT SELECT ON SCHEMA::{name} TO {name}")
        parts = urlparse(dsn)
        host = parts.netloc.rpartition("@")[2]
        yield name, dsn, f"mssql://{name}:{quote(password)}@{host}{parts.path}", run
    finally:
        for table in ("orders", "plain"):
            run(f"DROP TABLE IF EXISTS {name}.{table}")
        run(f"DROP SCHEMA IF EXISTS {name}")
        run(f"DROP USER IF EXISTS {name}")
        run(f"DROP LOGIN {name}")
        conn.close()


def test_a_read_only_login_is_told_what_is_hidden(reader, monkeypatch):
    from relational_schema_analyzer.connectors import mssql

    schema_name, admin, select_only, run = reader
    seen: list[tuple[str, dict]] = []

    class _Log:
        def info(self, *_a, **_k):
            pass

        def warning(self, event, **fields):
            seen.append((event, fields))

    monkeypatch.setattr(mssql, "logger", _Log())

    def tables(dsn):
        return mssql.SQLServerConnector(dsn, schema_name=schema_name).get_schema().tables

    full = tables(admin)
    assert seen == []
    assert {tuple(sorted(c.enum_values or ())) for c in full["orders"].check_constraints} == {
        ("open", "paid"),
        (),
    }

    partial = tables(select_only)
    assert partial["orders"].primary_key == ["id"]
    assert [c.expression for c in partial["orders"].check_constraints] == ["", ""]
    assert [event for event, _ in seen] == ["mssql_definitions_hidden"]
    fields = seen[0][1]
    assert (fields["check_constraints"], fields["column_defaults"]) == (2, 1)
    assert fields["tables"] == ["orders"]

    # The grant in the hint is the one that works.
    grant = fields["hint"].partition("; ")[2].partition(" shows")[0]
    run(grant.replace("<user>", schema_name))
    seen.clear()
    assert tables(select_only) == full
    assert seen == []
