"""Keys discovered from the data on Databricks (#18), through a recording driver.

There is no Databricks to run against here, so this checks what can be checked without
one: the SQL the probe sends (Unity Catalog's three-part names, the row limit inlined
because Spark SQL wants a constant, no parameters), that it parses as Databricks SQL,
that the timeout is set on the session, and the governor. The same SQL runs for real
on MySQL, whose dialect Databricks shares here (``_DerivedTableSampler``), in
``tests/integration/test_key_probe_live.py``.
"""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from relational_schema_analyzer import fk_inference as fk

DSN = "databricks://:tok@host/sql/1.0/warehouses/x?catalog=main&schema=sales"


@pytest.fixture
def driver(monkeypatch):
    """A databricks.sql stand-in: records every connect and statement, answers from a queue."""
    log: dict[str, Any] = {"connect": [], "sql": [], "answers": []}

    class _Cur:
        def execute(self, sql, params=None):
            log["sql"].append((" ".join(sql.split()), params))
            if log["answers"] and isinstance(log["answers"][0], Exception):
                raise log["answers"].pop(0)

        def fetchone(self):
            return log["answers"].pop(0) if log["answers"] else None

        def close(self):
            pass

    class _Conn:
        def cursor(self):
            return _Cur()

        def close(self):
            pass

    def connect(**kw):
        log["connect"].append(kw)
        return _Conn()

    sql_mod = types.ModuleType("databricks.sql")
    sql_mod.connect = connect  # type: ignore[attr-defined]
    dbx = types.ModuleType("databricks")
    dbx.sql = sql_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks", dbx)
    monkeypatch.setitem(sys.modules, "databricks.sql", sql_mod)
    return log


def _parses_as_databricks(sql: str) -> None:
    sqlglot = pytest.importorskip("sqlglot")
    sqlglot.parse_one(sql, read="databricks", error_level=sqlglot.ErrorLevel.RAISE)


def test_column_stats_sends_one_query_on_the_three_part_name(driver):
    driver["answers"] = [(20, 20, 20, 19, 19)]
    s = fk.DatabricksValueSampler(DSN, limit=100)
    assert s.column_stats("people", ["id", "email"], sample=True) == {
        "id": (20, 20, 20),
        "email": (20, 19, 19),
    }
    ((sql, params),) = driver["sql"]
    assert "FROM (SELECT `id`, `email` FROM `main`.`sales`.`people` LIMIT 100) AS s" in sql
    assert "COUNT(DISTINCT `id`)" in sql
    assert not params
    _parses_as_databricks(sql)


def test_combo_stats_reads_the_whole_table_when_not_sampling(driver):
    driver["answers"] = [(21, 20, 20)]
    s = fk.DatabricksValueSampler(DSN)
    assert s.combo_stats("visits", ["person", "day"], sample=False) == (21, 20, 20)
    ((sql, params),) = driver["sql"]
    assert "FROM `main`.`sales`.`visits` GROUP BY `person`, `day`" in sql
    assert "LIMIT" not in sql and not params
    _parses_as_databricks(sql)


def test_an_empty_table_counts_zero(driver):
    driver["answers"] = [(None, None, None)]
    assert fk.DatabricksValueSampler(DSN).combo_stats("t", ["a"], sample=True) == (0, 0, 0)


def test_a_failed_query_is_not_a_count(driver):
    driver["answers"] = [RuntimeError("TABLE_OR_VIEW_NOT_FOUND")]
    assert fk.DatabricksValueSampler(DSN).column_stats("nope", ["id"], sample=False) is None


def test_the_timeout_is_set_on_the_session(driver):
    driver["answers"] = [None, (3, 3, 3)]
    s = fk.DatabricksValueSampler(DSN, statement_timeout_s=30)
    s.combo_stats("t", ["a"], sample=False)
    assert driver["sql"][0] == ("SET STATEMENT_TIMEOUT = 30", None)
    _parses_as_databricks(driver["sql"][0][0])
    assert len(driver["connect"]) == 1


def test_no_timeout_sets_nothing(driver):
    driver["answers"] = [(3, 3, 3)]
    fk.DatabricksValueSampler(DSN).combo_stats("t", ["a"], sample=False)
    assert not any(sql.startswith("SET") for sql, _ in driver["sql"])


def test_the_budget_and_the_tag(driver, monkeypatch):
    events: list[tuple[str, dict]] = []

    class _Recorder:
        def warning(self, event, **kw):
            events.append((event, kw))

        def __getattr__(self, _name):
            return lambda *a, **k: None

    monkeypatch.setattr(fk, "logger", _Recorder())
    driver["answers"] = [(3, 3, 3)]
    s = fk.DatabricksValueSampler(DSN, max_queries=1, query_tag="run 9")
    assert s.combo_stats("t", ["a"], sample=False) == (3, 3, 3)
    assert s.combo_stats("t", ["a"], sample=False) is None
    assert s.stats["queries_run"] == 1 and s.stats["budget_exhausted"] is True
    assert events == [
        (
            "databricks_sampler_budget_exhausted",
            {"max_queries": 1, "query_tag": "run 9", "hint": "remaining probes return None"},
        )
    ]
