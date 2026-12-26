"""Keys discovered from the data on live MySQL and SQL Server (#18; opt-in).

The embedded engines (DuckDB, SQLite, CSV) run these checks in
``tests/test_key_probe_embedded.py``. MySQL and SQL Server need a server, and they are
where the checks matter most: both usually compare text by a case-insensitive
collation, so a probe that trusted the collation would call ``'abc'`` and ``'ABC'`` one
value and miss a key that is unique everywhere else. Each also enforces the timeout
and shows the tag on the server, which only a live server can confirm.

Run with::

    RUN_INTEGRATION=1 \\
      RSA_MYSQL_DSN=mysql://root:pw@127.0.0.1:3306/rsa_it \\
      RSA_MSSQL_DSN='mssql://sa:pw@127.0.0.1:1433/rsa_it' \\
      pytest tests/integration/test_key_probe_live.py

Each engine is skipped when its DSN is absent, and builds and drops its own schema.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Iterator

import pytest

from relational_schema_analyzer import fk_inference as fk
from relational_schema_analyzer.key_profiling import profile_primary_keys
from relational_schema_analyzer.types import Column, PhysicalSchema, Table

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_INTEGRATION") != "1", reason="integration tests are opt-in"
)

SCHEMA = "rsa_keyprobe_it"


def _rows() -> dict[str, list[tuple]]:
    people = [
        (i, None if i == 7 else f"p{i}@x.io", i % 3, 100 + i, "a" if i % 2 else "b")
        for i in range(1, 21)
    ]
    visits = [(p, d, f"r{(p + d) % 4}") for p in range(1, 6) for d in range(1, 5)]
    visits.append((6, None, "r0"))
    return {
        "people": people,
        "visits": visits,
        "empty_t": [],
        "big": [(i,) for i in range(1, 251)],
        # Four values by bytes; a case-insensitive, space-padding collation sees two.
        "codes": [("abc",), ("ABC",), ("x",), ("x ",)],
    }


def _ddl(q: Callable[[str], str], text: str, ci: str) -> list[str]:
    odd = q('odd "name"')
    return [
        f"CREATE TABLE {q(SCHEMA)}.people (id INT, email {text}, team INT, n INT, {odd} {text})",
        f"CREATE TABLE {q(SCHEMA)}.visits (person INT, day INT, room {text})",
        f"CREATE TABLE {q(SCHEMA)}.empty_t (a INT, b INT)",
        f"CREATE TABLE {q(SCHEMA)}.big (k INT)",
        f"CREATE TABLE {q(SCHEMA)}.codes (code {text} {ci})",
    ]


def _load(cur: Any, q: Callable[[str], str]) -> None:
    for table, rows in _rows().items():
        if rows:
            marks = ", ".join(["%s"] * len(rows[0]))
            cur.executemany(f"INSERT INTO {q(SCHEMA)}.{table} VALUES ({marks})", rows)


def _mysql() -> Iterator[tuple[Callable[..., Any], str]]:
    dsn = os.environ.get("RSA_MYSQL_DSN")
    if not dsn:
        pytest.skip("RSA_MYSQL_DSN not set")
    pymysql = pytest.importorskip("pymysql")
    from relational_schema_analyzer.connectors.mysql import _parse_mysql_url

    params = _parse_mysql_url(dsn)
    params.pop("database", None)
    conn = pymysql.connect(**params, autocommit=True)
    q = fk.quote_backtick
    cur = conn.cursor()
    cur.execute(f"DROP DATABASE IF EXISTS {q(SCHEMA)}")
    cur.execute(f"CREATE DATABASE {q(SCHEMA)}")
    # utf8mb4_general_ci: case-insensitive and space-padding, the trap being tested.
    for stmt in _ddl(q, "VARCHAR(50)", "COLLATE utf8mb4_general_ci"):
        cur.execute(stmt)
    _load(cur, q)
    try:
        yield (lambda **kw: fk.MySQLValueSampler(dsn, schema_name=SCHEMA, **kw)), "mysql"
    finally:
        cur.execute(f"DROP DATABASE IF EXISTS {q(SCHEMA)}")
        conn.close()


def _mssql() -> Iterator[tuple[Callable[..., Any], str]]:
    dsn = os.environ.get("RSA_MSSQL_DSN")
    if not dsn:
        pytest.skip("RSA_MSSQL_DSN not set")
    pymssql = pytest.importorskip("pymssql")
    from relational_schema_analyzer.connectors.mssql import _parse_mssql_url

    conn = pymssql.connect(**_parse_mssql_url(dsn), autocommit=True)
    q = fk.quote_bracket
    cur = conn.cursor()

    def drop() -> None:
        for t in ("people", "visits", "empty_t", "big", "codes"):
            cur.execute(f"DROP TABLE IF EXISTS {q(SCHEMA)}.{t}")
        cur.execute(f"DROP SCHEMA IF EXISTS {q(SCHEMA)}")

    drop()
    cur.execute(f"CREATE SCHEMA {q(SCHEMA)}")
    for stmt in _ddl(q, "NVARCHAR(50)", "COLLATE SQL_Latin1_General_CP1_CI_AS"):
        cur.execute(stmt)
    _load(cur, q)
    try:
        yield (lambda **kw: fk.SQLServerValueSampler(dsn, schema_name=SCHEMA, **kw)), "sqlserver"
    finally:
        drop()
        conn.close()


@pytest.fixture(params=["mysql", "sqlserver"], scope="module")
def engine(request):
    gen = (_mysql if request.param == "mysql" else _mssql)()
    yield next(gen)
    next(gen, None)


@pytest.fixture
def make(engine):
    build, _ = engine
    made: list[Any] = []

    def _make(**kw):
        s = build(**kw)
        made.append(s)
        return s

    yield _make
    for s in made:
        s.close()


def test_column_stats(make):
    s = make(limit=100)
    got = s.column_stats("people", ["id", "email", "team", "n", 'odd "name"'], sample=False)
    assert got == {
        "id": (20, 20, 20),
        "email": (20, 19, 19),
        "team": (20, 20, 3),
        "n": (20, 20, 20),
        'odd "name"': (20, 20, 2),
    }


def test_combo_stats(make):
    s = make(limit=100)
    assert s.combo_stats("visits", ["person", "day"], sample=False) == (21, 20, 20)
    assert s.combo_stats("visits", ["person"], sample=False) == (21, 21, 6)


def test_the_collation_does_not_merge_values(make):
    s = make()
    assert s.column_stats("codes", ["code"], sample=False) == {"code": (4, 4, 4)}
    assert s.combo_stats("codes", ["code"], sample=True) == (4, 4, 4)


def test_the_sample_reads_exactly_limit_rows(make):
    s = make(limit=100)
    assert s.column_stats("big", ["k"], sample=True) == {"k": (100, 100, 100)}
    assert s.combo_stats("big", ["k"], sample=True) == (100, 100, 100)
    assert s.combo_stats("big", ["k"], sample=False) == (250, 250, 250)


def test_empty_and_missing(make):
    s = make()
    assert s.column_stats("empty_t", ["a", "b"], sample=False) == {"a": (0, 0, 0), "b": (0, 0, 0)}
    assert s.combo_stats("empty_t", ["a", "b"], sample=True) == (0, 0, 0)
    assert s.column_stats("no_such_table", ["id"], sample=False) is None
    assert s.combo_stats("people", ["no_such_column"], sample=False) is None


def test_profiling_end_to_end(make):
    def table(name: str, cols: list[str]) -> Table:
        return Table(name=name, columns=[Column(name=c, data_type="INT") for c in cols])

    schema = PhysicalSchema(
        tables={
            "people": table("people", ["id", "team", "n"]),
            "codes": Table(name="codes", columns=[Column(name="code", data_type="VARCHAR")]),
        }
    )
    profile = profile_primary_keys(schema, make())
    assert profile.best("people").columns == ("id",)
    # Unique by bytes, though not by the collation: still a key.
    assert profile.best("codes").columns == ("code",)
    assert not profile.not_evaluated


def test_the_budget(make):
    s = make(max_queries=2)
    assert s.column_stats("people", ["id"], sample=False) is not None
    assert s("visits", "person", "people", "id") is not None
    assert s.combo_stats("people", ["id"], sample=False) is None
    assert s.stats["queries_run"] == 2 and s.stats["budget_exhausted"] is True


def test_the_server_enforces_the_timeout_and_the_sampler_carries_on(make, engine):
    s = make(statement_timeout_s=1)
    if engine[1] == "mysql":
        # A count it must really do (2.5 s here without the timeout). MySQL counts a
        # plain cross join without reading it, and stops SLEEP or BENCHMARK at the
        # timeout without raising, so neither would show anything.
        big = f"{fk.quote_backtick(SCHEMA)}.big"
        slow = (
            "SELECT COUNT(DISTINCT a.k * 1000000 + b.k * 1000 + c.k) "
            f"FROM {big} a, {big} b, {big} c"
        )
    else:
        slow = "WAITFOR DELAY '00:00:05'; SELECT 1"
    assert s._row(slow, ()) is None
    assert s.column_stats("people", ["id"], sample=False) == {"id": (20, 20, 20)}


def test_the_server_shows_the_tag(make, engine):
    s = make(query_tag="rsa-key-probe-it")
    if engine[1] == "mysql":
        row = s._row(
            "SELECT ATTR_VALUE FROM performance_schema.session_connect_attrs "
            "WHERE PROCESSLIST_ID = CONNECTION_ID() AND ATTR_NAME = 'program_name'",
            (),
        )
    else:
        row = s._row("SELECT APP_NAME()", ())
    assert row == ("rsa-key-probe-it",)


def test_a_probe_leaves_no_lock_behind(make, engine):
    """A probe must not keep a transaction open: on MySQL that held a metadata lock on
    every table read, so an ALTER TABLE waited until the sampler closed."""
    if engine[1] != "mysql":
        pytest.skip("SQL Server releases its read locks at the end of each statement")
    pymysql = pytest.importorskip("pymysql")
    from relational_schema_analyzer.connectors.mysql import _parse_mysql_url

    s = make()
    assert s.column_stats("big", ["k"], sample=False) == {"k": (250, 250, 250)}
    params = _parse_mysql_url(os.environ["RSA_MYSQL_DSN"])
    other = pymysql.connect(**params, autocommit=True)
    try:
        cur = other.cursor()
        cur.execute("SET SESSION lock_wait_timeout = 3")
        cur.execute(f"ALTER TABLE {fk.quote_backtick(SCHEMA)}.big ADD COLUMN extra INT")
        cur.execute(f"ALTER TABLE {fk.quote_backtick(SCHEMA)}.big DROP COLUMN extra")
    finally:
        other.close()
