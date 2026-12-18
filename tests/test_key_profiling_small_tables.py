"""A small table's only unique column keeps its full score (#125).

Under 10 rows, "every value differs" is weak evidence, so a unique column's score was
halved -- always. That took the only possible key of many small tables below the
default cut-off: a list of six options, revenue for each of six years, orders on each
of three dates. Their other columns repeat values or are figures, so the data has
still singled the key out. The halving stays where it protects something: a small table
with several unique columns, any of which could be so by chance. The tables below are
those shapes; an in-memory probe stands in for a database.
"""

from __future__ import annotations

from typing import Optional, Sequence

from relational_schema_analyzer.key_profiling import draft_key_overlay, profile_primary_keys
from relational_schema_analyzer.types import Column, PhysicalSchema, Table


class _RowsProbe:
    """A KeyProbe over rows held in memory."""

    limit = 10_000

    def __init__(self, rows: dict[str, list[dict]]) -> None:
        self.rows = rows

    def column_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[dict[str, tuple[int, int, int]]]:
        data = self.rows[table]
        out = {}
        for c in columns:
            vals = [r[c] for r in data if r[c] is not None]
            out[c] = (len(data), len(vals), len(set(vals)))
        return out

    def combo_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[tuple[int, int, int]]:
        data = self.rows[table]
        full = [
            tuple(r[c] for c in columns) for r in data if all(r[c] is not None for c in columns)
        ]
        return len(data), len(full), len(set(full))


_TYPES = {
    "TotalRevenue": "DOUBLE",
    "OrderYear": "BIGINT",
    "Order Date": "TIMESTAMP",
    "Total Orders": "BIGINT",
    "StoreID": "BIGINT",
    "Total Sales": "DOUBLE",
    "id": "INTEGER",
}


def _schema(rows: dict[str, list[dict]], keys: Optional[dict[str, list[str]]] = None):
    keys = keys or {}
    return PhysicalSchema(
        tables={
            name: Table(
                name=name,
                columns=[Column(name=c, data_type=_TYPES.get(c, "VARCHAR")) for c in data[0]],
                primary_key=keys.get(name, []),
            )
            for name, data in rows.items()
        }
    )


def _draft(rows: dict[str, list[dict]]):
    return draft_key_overlay(_schema(rows), _RowsProbe(rows))


def test_a_one_column_list_is_keyed_by_that_column():
    rows = {"user_selection": [{"Selection Options": f"option {i}"} for i in range(6)]}
    key = _draft(rows).primary_keys["user_selection"]
    assert key.columns == ("Selection Options",)
    assert "only 6 rows, but it is the only column that could be a key" in key.reasons


def test_a_figure_per_year_is_keyed_by_the_year():
    # The revenue is a float, which is never a key; the year is all that is left.
    rows = {
        "revenue_per_year": [
            {"TotalRevenue": str(1000.5 * i), "OrderYear": str(2018 + i)} for i in range(6)
        ]
    }
    assert _draft(rows).primary_keys["revenue_per_year"].columns == ("OrderYear",)


def test_orders_per_date_are_keyed_by_the_date_when_the_totals_repeat():
    rows = {
        "orders_per_date": [
            {"Order Date": "2026-03-01", "Total Orders": "7"},
            {"Order Date": "2026-03-02", "Total Orders": "7"},
            {"Order Date": "2026-03-03", "Total Orders": "9"},
        ]
    }
    key = _draft(rows).primary_keys["orders_per_date"]
    assert key.columns == ("Order Date",)
    assert "only 3 rows, but every other column that could be a key repeats a value" in (
        key.reasons
    )


def test_several_unique_columns_in_a_small_table_are_still_discounted():
    # Two stores: the ID and the name are both unique, and either could be by chance.
    rows = {
        "top_stores": [
            {"StoreID": "4", "StoreName": "North", "Total Sales": "10.5"},
            {"StoreID": "7", "StoreName": "South", "Total Sales": "9.5"},
        ]
    }
    profile = profile_primary_keys(_schema(rows), _RowsProbe(rows))
    for key in profile.candidates["top_stores"]:
        assert "only 2 rows: uniqueness is weak evidence" in key.reasons


def test_a_one_row_table_is_still_discounted():
    rows = {"settings": [{"Mode": "fast"}]}
    key = profile_primary_keys(_schema(rows), _RowsProbe(rows)).best("settings")
    assert "only 1 rows: uniqueness is weak evidence" in key.reasons


def test_an_additional_key_on_a_keyed_table_is_still_discounted():
    # Beside a declared key, only columns named like keys are looked at, so being the
    # only unique one among them says nothing about the rest of the table.
    rows = {"orders": [{"id": str(i), "order_no": f"N{i}", "note": "x"} for i in range(4)]}
    profile = profile_primary_keys(_schema(rows, {"orders": ["id"]}), _RowsProbe(rows))
    (extra,) = profile.additional["orders"]
    assert extra.columns == ("order_no",)
    assert "only 4 rows: uniqueness is weak evidence" in extra.reasons
