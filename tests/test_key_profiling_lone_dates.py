"""A date unique by chance is not a table's key (#119).

In a small table a timestamp is often unique by accident: one payment per day, in a
table of member, schedule and trainer IDs whose real key combines those columns. Such a
date scored exactly the default cut-off (0.5, less 0.2 for a timestamp) and was proposed
as the key. A date is still the key of a table grained by it -- orders per date, a
calendar -- whose other columns are figures, not keys. The tables below are those
shapes; an in-memory probe stands in for a database.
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
    "PayDate": "TIMESTAMP",
    "StartDate": "TIMESTAMP",
    "Order Date": "TIMESTAMP",
    "Date": "DATE",
    "date_key": "DATE",
    "taken_at": "TIMESTAMP",
    "Amount": "DOUBLE",
    "Total Orders": "BIGINT",
    "Year": "INTEGER",
    "UnitSold": "BIGINT",
}


def _schema(rows: dict[str, list[dict]]) -> PhysicalSchema:
    return PhysicalSchema(
        tables={
            name: Table(
                name=name,
                columns=[Column(name=c, data_type=_TYPES.get(c, "VARCHAR")) for c in data[0]],
            )
            for name, data in rows.items()
        }
    )


def _single(rows: dict[str, list[dict]], table: str, column: str):
    profile = profile_primary_keys(_schema(rows), _RowsProbe(rows))
    return next(k for k in profile.candidates[table] if k.columns == (column,))


# Fifteen payments, each on its own day: PayDate is unique, and nothing else is. The
# real key is the member, schedule, trainer and dates together.
_PAYMENTS = [
    {
        "MemberID": str(1 + i % 5),
        "ScheduleCode": f"S{i % 3}",
        "TrainerID": str(1 + i % 4),
        "StartDate": f"2026-01-{1 + i % 5:02d}",
        "PayDate": f"2026-02-{1 + i:02d}",
        "Amount": str(10.5 * (1 + i % 2)),
    }
    for i in range(15)
]


def test_a_date_unique_beside_key_columns_scores_below_the_cut_off():
    pay = _single({"payment": _PAYMENTS}, "payment", "PayDate")
    assert pay.score < 0.3
    assert (
        "the table also has columns named like keys (MemberID, ScheduleCode, TrainerID), "
        "so a date unique on its own is more likely a coincidence than the key"
    ) in pay.reasons


def test_such_a_date_is_not_proposed_when_no_combination_is_found():
    # No combination checks allowed: the composite search stops at once, so only the
    # lone date is left -- and it is listed, not proposed.
    rows = {"payment": _PAYMENTS}
    draft = draft_key_overlay(_schema(rows), _RowsProbe(rows), max_pair_checks=0)
    assert "payment" not in draft.primary_keys
    assert draft.no_key_proposed["payment"].startswith("best candidate ['PayDate'] scored 0.15")


# Orders per date: the date is the grain, and the other column is a figure.
_ORDERS_PER_DATE = [
    {"Order Date": f"2026-03-{d:02d}", "Total Orders": str(d % 4 * 7)} for d in range(1, 13)
]


def test_a_date_beside_only_figures_is_still_the_key():
    rows = {"total_orders_per_date": _ORDERS_PER_DATE}
    draft = draft_key_overlay(_schema(rows), _RowsProbe(rows))
    assert draft.primary_keys["total_orders_per_date"].columns == ("Order Date",)
    assert round(draft.primary_keys["total_orders_per_date"].score, 2) == 0.35


# A calendar: Date is unique; Year and Month are periods, not keys.
_CALENDAR = [
    {"Date": f"2026-{m:02d}-{d:02d}", "Year": "2026", "Month": f"M{m}"}
    for m in range(1, 4)
    for d in range(1, 6)
]


def test_a_calendar_keeps_its_date_as_the_key():
    rows = {"calendar": _CALENDAR}
    draft = draft_key_overlay(_schema(rows), _RowsProbe(rows))
    assert draft.primary_keys["calendar"].columns == ("Date",)


def test_month_and_week_numbers_do_not_mark_a_calendars_date_down():
    # `Month Number` and `WeekNo` end like identifiers, but they are parts of the date.
    rows = {
        "calendar": [
            {**r, "Month Number": str(i // 5 + 1), "WeekNo": str(i // 7 + 1)}
            for i, r in enumerate(_CALENDAR)
        ]
    }
    draft = draft_key_overlay(_schema(rows), _RowsProbe(rows))
    assert draft.primary_keys["calendar"].columns == ("Date",)
    assert not any("named like keys" in r for r in draft.primary_keys["calendar"].reasons)


def test_a_date_named_like_a_key_is_not_marked_down():
    rows = {
        "store_days": [
            {"date_key": f"2026-04-{d:02d}", "store_id": "1", "UnitSold": str(d)}
            for d in range(1, 13)
        ]
    }
    key = _single(rows, "store_days", "date_key")
    assert not any("coincidence" in r for r in key.reasons)
    assert round(key.score, 2) == 0.5  # 0.5 unique, +0.15 identifier, +0.05 first, -0.2 date


def test_a_column_named_after_a_table_counts_as_a_key_column():
    # `Product` beside a `products` table is a reference by name, like ProductID.
    rows = {
        "products": [{"product_id": str(i), "label": f"p{i}"} for i in range(3)],
        "readings": [
            {"Product": f"p{i % 3}", "taken_at": f"2026-05-{1 + i:02d}", "note": "ok"}
            for i in range(12)
        ],
    }
    taken = _single(rows, "readings", "taken_at")
    assert any("columns named like keys (Product)" in r for r in taken.reasons)
    assert taken.score < 0.3


def test_a_period_named_column_that_is_not_a_date_type_is_unchanged():
    # `ModYearReg` is a code (model, year and region run together), typed as text: the
    # rule is about date and time types, so its score is not marked down beside ModelID and
    # YearID.
    rows = {
        "append1": [
            {
                "ModYearReg": f"M{i % 4}-{2020 + i // 4}-AB",
                "UnitSold": str(i),
                "ModelID": f"M{i % 4}",
                "YearID": str(2020 + i // 4),
            }
            for i in range(12)
        ]
    }
    key = _single(rows, "append1", "ModYearReg")
    assert not any("coincidence" in r for r in key.reasons)
    assert round(key.score, 2) == 0.55  # 0.5 unique, +0.05 first
