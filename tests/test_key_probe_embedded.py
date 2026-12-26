"""Keys discovered from the data on DuckDB, SQLite and CSV (#18).

``profile_primary_keys`` / ``draft_key_overlay`` reach an engine through ``KeyProbe``:
``column_stats`` and ``combo_stats``. Only Postgres and Snowflake implemented them, so
the feature built for sources that declare no keys could not run on files, which never
declare any. These three engines are embedded, so everything here runs against real
files: counts, NULLs, duplicates, case and padding, the sample bound, awkward names,
end-to-end profiling, and the governor (budget, timeout, tag, one connection try).
The server engines run the same checks in ``tests/integration/test_key_probe_live.py``.
"""

from __future__ import annotations

import csv
import sqlite3
from typing import Any, Callable

import pytest

from relational_schema_analyzer import fk_inference as fk
from relational_schema_analyzer.key_profiling import draft_key_overlay, profile_primary_keys
from relational_schema_analyzer.types import Column, PhysicalSchema, Table

duckdb = pytest.importorskip("duckdb")

#: ``n`` and a name with a quote in it, to show the probe's own aliases cannot collide
#: with a column and that every identifier is quoted.
_DDL = [
    'CREATE TABLE people (id INTEGER, email VARCHAR, team INTEGER, n INTEGER, "odd ""name""" VARCHAR)',
    "CREATE TABLE visits (person INTEGER, day INTEGER, room VARCHAR)",
    "CREATE TABLE empty_t (a INTEGER, b INTEGER)",
    "CREATE TABLE big (k INTEGER)",
    "CREATE TABLE codes (code VARCHAR)",
]


def _rows() -> dict[str, list[tuple]]:
    people = [
        # id unique; email unique but one NULL; team repeats; n unique; odd repeats
        (i, None if i == 7 else f"p{i}@x.io", i % 3, 100 + i, "a" if i % 2 else "b")
        for i in range(1, 21)
    ]
    # (person, day) unique; one row with a NULL day; room repeats
    visits = [(p, d, f"r{(p + d) % 4}") for p in range(1, 6) for d in range(1, 5)]
    visits.append((6, None, "r0"))
    big = [(i,) for i in range(1, 251)]
    # Four values, by bytes: a case-insensitive or space-padding comparison sees fewer.
    codes = [("abc",), ("ABC",), ("x",), ("x ",)]
    return {"people": people, "visits": visits, "empty_t": [], "big": big, "codes": codes}


#: Column names per table, for the CSV headers.
_COLUMNS = {
    "people": ["id", "email", "team", "n", 'odd "name"'],
    "visits": ["person", "day", "room"],
    "empty_t": ["a", "b"],
    "big": ["k"],
    "codes": ["code"],
}


def _duckdb_file(tmp_path) -> str:
    path = str(tmp_path / "keys.duckdb")
    con = duckdb.connect(path)
    for stmt in _DDL:
        con.execute(stmt)
    for table, rows in _rows().items():
        if rows:
            marks = ", ".join("?" * len(rows[0]))
            con.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    con.close()
    return path


def _sqlite_file(tmp_path) -> str:
    path = str(tmp_path / "keys.sqlite")
    con = sqlite3.connect(path)
    for stmt in _DDL:
        con.execute(stmt.replace("VARCHAR", "TEXT"))
    for table, rows in _rows().items():
        if rows:
            marks = ", ".join("?" * len(rows[0]))
            con.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    con.commit()
    con.close()
    return path


def _csv_dir(tmp_path) -> str:
    """One file per table; a NULL is an empty field, which CSV reads as absent."""
    folder = tmp_path / "keys_csv"
    folder.mkdir()
    for table, rows in _rows().items():
        with open(folder / f"{table}.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(_COLUMNS[table])
            w.writerows(["" if v is None else v for v in r] for r in rows)
    return str(folder)


ENGINES: dict[str, tuple[Callable[..., Any], Callable[[Any], str]]] = {
    "duckdb": (fk.DuckDbValueSampler, _duckdb_file),
    "sqlite": (fk.SqliteValueSampler, _sqlite_file),
    "csv": (fk.CsvValueSampler, _csv_dir),
}


@pytest.fixture(params=sorted(ENGINES))
def make(request, tmp_path):
    cls, build = ENGINES[request.param]
    path = build(tmp_path)
    made: list[Any] = []

    def _make(**kw):
        s = cls(path, **kw)
        made.append(s)
        return s

    _make.engine = request.param  # type: ignore[attr-defined]
    _make.path = path  # type: ignore[attr-defined]
    yield _make
    for s in made:
        s.close()


# ── The counts ─────────────────────────────────────────────────────


def test_column_stats_counts_rows_values_and_distinct_values(make):
    s = make(limit=100)
    # The CSV connector, like Polars, keeps a header's doubled quotes; the probe is asked
    # for names as the connector reports them.
    odd = 'odd ""name""' if make.engine == "csv" else 'odd "name"'
    got = s.column_stats("people", ["id", "email", "team", "n", odd], sample=False)
    assert got == {
        "id": (20, 20, 20),
        "email": (20, 19, 19),
        "team": (20, 20, 3),
        "n": (20, 20, 20),
        odd: (20, 20, 2),
    }


def test_combo_stats_leaves_rows_with_a_null_out_of_the_distinct_keys(make):
    s = make(limit=100)
    assert s.combo_stats("visits", ["person", "day"], sample=False) == (21, 20, 20)
    assert s.combo_stats("visits", ["person"], sample=False) == (21, 21, 6)
    assert s.combo_stats("people", ["team", "n"], sample=False) == (20, 20, 20)


def test_values_differing_in_case_or_padding_are_different_values(make):
    s = make()
    assert s.column_stats("codes", ["code"], sample=False) == {"code": (4, 4, 4)}
    assert s.combo_stats("codes", ["code"], sample=True) == (4, 4, 4)


def test_the_sample_reads_exactly_limit_rows(make):
    # The profiler reads "fewer rows than limit" as "the sample was the whole table".
    s = make(limit=100)
    assert s.column_stats("big", ["k"], sample=True) == {"k": (100, 100, 100)}
    assert s.column_stats("big", ["k"], sample=False) == {"k": (250, 250, 250)}
    assert s.combo_stats("big", ["k"], sample=True) == (100, 100, 100)
    assert s.combo_stats("big", ["k"], sample=False) == (250, 250, 250)


def test_an_empty_table_is_counted_not_declined(make):
    s = make()
    assert s.column_stats("empty_t", ["a", "b"], sample=False) == {"a": (0, 0, 0), "b": (0, 0, 0)}
    assert s.combo_stats("empty_t", ["a", "b"], sample=True) == (0, 0, 0)


def test_what_cannot_be_measured_is_none_not_a_count(make):
    s = make()
    assert s.column_stats("no_such_table", ["id"], sample=False) is None
    # SQLite would read a double-quoted unknown name as a string, a constant: on a
    # one-row table that is "unique", so a missing column must fail instead.
    assert s.combo_stats("people", ["no_such_column"], sample=False) is None
    assert s.column_stats("people", ["no_such_column"], sample=True) is None
    assert s("visits", "no_such_column", "people", "id") is None
    assert s.column_stats("people", [], sample=False) == {}
    assert s.combo_stats("people", [], sample=False) is None


# ── End to end ─────────────────────────────────────────────────────


def _schema() -> PhysicalSchema:
    def table(name: str, cols: list[tuple[str, str]]) -> Table:
        return Table(name=name, columns=[Column(name=c, data_type=t) for c, t in cols])

    return PhysicalSchema(
        tables={
            "people": table(
                "people",
                [("id", "INTEGER"), ("email", "VARCHAR"), ("team", "INTEGER"), ("n", "INTEGER")],
            ),
            "visits": table(
                "visits", [("person", "INTEGER"), ("day", "INTEGER"), ("room", "VARCHAR")]
            ),
        }
    )


def test_the_sampler_is_a_key_probe_for_profiling_and_the_draft(make):
    s = make()
    profile = profile_primary_keys(_schema(), s)
    assert profile.candidates["people"][0].columns == ("id",)
    assert not profile.not_evaluated
    draft = draft_key_overlay(_schema(), s, sampler=s)
    assert draft.primary_keys["people"].columns == ("id",)
    # visits has a NULL day, so no key: reported, not guessed.
    assert "visits" not in draft.primary_keys
    assert "visits" in draft.no_key_proposed


# ── The governor ───────────────────────────────────────────────────


def test_the_budget_caps_every_query_and_says_so(make):
    # An overlap probe counts too: one query, or two reads for CSV (both columns).
    spent = 1 + (2 if make.engine == "csv" else 1)
    s = make(max_queries=spent)
    assert s.column_stats("people", ["id"], sample=False) is not None
    assert s("visits", "person", "people", "id") is not None
    assert s.combo_stats("people", ["id"], sample=False) is None
    assert s.stats == {
        "queries_run": spent,
        "max_queries": spent,
        "cache_hits": 0,
        "budget_exhausted": True,
        "connect_failed": False,
    }


def test_a_query_past_the_timeout_is_interrupted_and_the_sampler_carries_on(make, monkeypatch):
    s = make(statement_timeout_s=1)
    if make.engine == "csv":
        # A read cannot be interrupted, so it is abandoned: the answer comes at once.
        import time

        import polars as pl

        real = pl.read_csv
        monkeypatch.setattr(pl, "read_csv", lambda *a, **k: (time.sleep(3), real(*a, **k))[1])
        started = time.monotonic()
        assert s.column_stats("people", ["id"], sample=False) is None
        assert time.monotonic() - started < 2
        monkeypatch.setattr(pl, "read_csv", real)
        assert s.column_stats("people", ["id"], sample=False) == {"id": (20, 20, 20)}
        return
    slow = (
        "SELECT COUNT(DISTINCT i % 1000003) FROM range(5000000000) t(i)"
        if make.engine == "duckdb"
        else "WITH RECURSIVE r(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM r) "
        "SELECT COUNT(*) FROM (SELECT i FROM r LIMIT 5000000000)"
    )
    assert s._row(slow, ()) is None
    assert s.column_stats("people", ["id"], sample=False) == {"id": (20, 20, 20)}


def test_a_timer_that_outlives_its_query_interrupts_nothing(make):
    s = make(statement_timeout_s=1)
    assert s.column_stats("people", ["id"], sample=False) == {"id": (20, 20, 20)}
    import time

    time.sleep(1.2)
    assert s.combo_stats("people", ["id"], sample=False) == (20, 20, 20)


def test_the_tag_is_on_every_warning(make, monkeypatch):
    events: list[tuple[str, dict]] = []

    class _Recorder:
        def warning(self, event, **kw):
            events.append((event, kw))

        def __getattr__(self, _name):
            return lambda *a, **k: None

    monkeypatch.setattr(fk, "logger", _Recorder())
    s = make(max_queries=1, query_tag="suggest-keys run 7")
    s.column_stats("people", ["no_such_column"], sample=False)
    s.column_stats("people", ["id"], sample=False)
    names = [e for e, _ in events]
    failed = (
        "csv_sampler_read_failed" if make.engine == "csv" else f"{make.engine}_sampler_query_failed"
    )
    assert names == [failed, f"{make.engine}_sampler_budget_exhausted"]
    assert all(kw["query_tag"] == "suggest-keys run 7" for _, kw in events)


def test_a_connection_that_fails_is_tried_once(make, tmp_path):
    cls = type(make())
    s = cls(str(tmp_path / "missing" / "nothing.db"))
    try:
        assert s.column_stats("people", ["id"], sample=False) is None
        assert s.combo_stats("people", ["id"], sample=False) is None
        assert s.stats["connect_failed"] is True
        assert s.stats["queries_run"] == 0
    finally:
        s.close()


@pytest.mark.parametrize("kw", [{"max_queries": 0}, {"statement_timeout_s": 0}])
def test_a_governor_that_allows_nothing_is_refused(make, kw):
    with pytest.raises(ValueError):
        make(**kw)


def test_the_factory_passes_the_governor_on(make):
    s = fk.create_value_sampler(
        make.engine, make.path, max_queries=5, statement_timeout_s=3, query_tag="t"
    )
    try:
        assert (s.max_queries, s.statement_timeout_s, s.query_tag) == (5, 3, "t")
    finally:
        s.close()
