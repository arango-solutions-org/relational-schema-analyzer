"""Live Postgres: a login with SELECT alone sees the same keys as the owner.

Opt-in like the other live tests: ``RUN_INTEGRATION=1`` and ``RSA_PG_DSN``, whose login
must be able to create a role.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="opt-in"),
]


@pytest.fixture()
def logins():
    """A throwaway schema and its name, with the owner's DSN and a read-only one."""
    dsn = os.environ.get("RSA_PG_DSN")
    if not dsn:
        pytest.skip("RSA_PG_DSN not set")
    psycopg = pytest.importorskip("psycopg")
    from psycopg.conninfo import make_conninfo

    name = f"rsa_reader_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name} LOGIN PASSWORD '{name}'")
        try:
            c.execute(f"CREATE SCHEMA {name}")
            c.execute(f"SET search_path TO {name}")
            c.execute("CREATE TABLE orders (id INT PRIMARY KEY, ref TEXT UNIQUE)")
            # Neither key is declared in column order.
            c.execute(
                "CREATE TABLE lines (sku TEXT, line INT, order_id INT REFERENCES orders, "
                "PRIMARY KEY (order_id, line), UNIQUE (line, sku))"
            )
            c.execute("CREATE TABLE profile (order_id INT PRIMARY KEY REFERENCES orders)")
            # A foreign key may share its name with another table's key.
            c.execute(
                "CREATE TABLE notes (body TEXT, about INT, "
                "CONSTRAINT orders_pkey FOREIGN KEY (about) REFERENCES orders)"
            )
            c.execute("CREATE MATERIALIZED VIEW refs AS SELECT ref FROM orders")
            c.execute("CREATE UNIQUE INDEX ON refs (ref)")
            c.execute(f"GRANT USAGE ON SCHEMA {name} TO {name}")
            c.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {name} TO {name}")
            yield name, dsn, make_conninfo(dsn, user=name, password=name)
        finally:
            c.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")
            c.execute(f"DROP ROLE {name}")


def test_a_read_only_login_sees_the_owners_keys(logins):
    from relational_schema_analyzer.connectors.postgres import PostgresConnector

    schema_name, owner, reader = logins
    seen = PostgresConnector(reader, schema_name=schema_name).get_schema().tables
    assert {n: (t.primary_key, t.unique_constraints) for n, t in seen.items()} == {
        "orders": (["id"], [["ref"]]),
        "lines": (["order_id", "line"], [["line", "sku"]]),
        "profile": (["order_id"], []),
        "notes": ([], []),
        "refs": ([], [["ref"]]),
    }
    assert seen == PostgresConnector(owner, schema_name=schema_name).get_schema().tables
