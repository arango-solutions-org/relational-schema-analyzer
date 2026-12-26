"""Composite keys beyond pairs of identifiers (#118).

The composite search used to try only pairs in which both columns were named like
identifiers, and only when no single column was unique at all. Keys made of an
identifier and a date, of a column named after another table, or of three columns were
never tried; a date or a reference that happened to be unique in a small table stopped
the search; and the "no key" reason claimed every pair had been checked. The tables
below are those shapes; an in-memory probe stands in for a database.
"""

from __future__ import annotations

from typing import Optional, Sequence

from relational_schema_analyzer.key_profiling import draft_key_overlay, profile_primary_keys
from relational_schema_analyzer.types import Column, PhysicalSchema, Table


class _RowsProbe:
    """A KeyProbe over rows held in memory, counting the combination checks it answers."""

    limit = 10_000

    def __init__(self, rows: dict[str, list[dict]]) -> None:
        self.rows = rows
        self.combo_checks = 0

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
        self.combo_checks += 1
        data = self.rows[table]
        full = [
            tuple(r[c] for c in columns) for r in data if all(r[c] is not None for c in columns)
        ]
        return len(data), len(full), len(set(full))


_TYPES = {
    "read_date": "DATE",
    "sale_date": "DATE",
    "PayDate": "DATE",
    "StartDate": "DATE",
    "AB UnitSold": "INTEGER",
    "Date": "DATE",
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


def _profile(rows: dict[str, list[dict]], **kw):
    probe = _RowsProbe(rows)
    return profile_primary_keys(_schema(rows), probe, **kw), probe


# Readings: one per meter per day. Neither column alone is unique; the pair is, and
# only one of them is named like an identifier.
_READINGS = [
    {"meter_id": m, "read_date": f"2026-01-{d:02d}", "kwh": str(m * d)}
    for m in range(1, 5)
    for d in range(1, 6)
]


def test_an_identifier_with_a_date_is_a_key():
    profile, _ = _profile({"readings": _READINGS})
    best = profile.best("readings")
    assert best is not None and best.columns == ("meter_id", "read_date")
    assert "identifiers with a date or period, the shape of records over time" in best.reasons


def test_a_column_named_after_a_table_joins_the_search():
    # `Product` is named after `products`; `Item Code` is an identifier.
    rows = {
        "products": [{"Product Code": f"P{i}", "Name": f"n{i}"} for i in range(12)],
        "bom": [
            {"Product": f"Prod {p}", "Item Code": f"ITEM-{i}", "Qty": f"{p}{i}"}
            for p in "AB"
            for i in range(6)
        ],
    }
    profile, _ = _profile(rows)
    best = profile.best("bom")
    assert best is not None and best.columns == ("Product", "Item Code")
    assert "every column named like an identifier or after a table" in best.reasons


def test_a_date_unique_by_accident_does_not_stop_the_search():
    # Every payment falls on a different day, so PayDate alone is unique. It used to be
    # proposed (or, under the cut-off, leave the table keyless) without a pair being tried.
    rows = {
        "payment": [
            {"MemberID": m, "PayDate": f"2026-{m:02d}-{d:02d}", "Amount": "50"}
            for m in range(1, 5)
            for d in range(1, 4)
        ]
    }
    profile, _ = _profile(rows)
    ranked = [k.columns for k in profile.candidates["payment"]]
    assert ranked[0] == ("MemberID", "PayDate")
    assert ("PayDate",) in ranked[1:]


def test_a_reference_unique_by_accident_loses_to_the_pair_of_references():
    # One attendance row per subject today: `Subject ID` alone is unique, but it is a
    # reference to subjects, as `Student ID` is to students. The table links the two.
    rows = {
        "students": [{"Student ID": s, "Name": f"s{s}"} for s in range(1, 5)],
        "subjects": [{"Subject ID": f"SUB{i:03d}", "Title": f"t{i}"} for i in range(1, 13)],
        "attendance": [
            {"Student ID": 1 + (i - 1) // 3, "Subject ID": f"SUB{i:03d}", "Attended": str(i)}
            for i in range(1, 13)
        ],
    }
    profile, _ = _profile(rows)
    ranked = [k.columns for k in profile.candidates["attendance"]]
    assert ranked[0] == ("Student ID", "Subject ID")
    assert ("Subject ID",) in ranked


def test_a_convincing_single_column_still_skips_the_composite_search():
    rows = {
        "orders": [
            {"order_id": i, "customer_id": i % 3, "order_date": f"2026-01-{i:02d}"}
            for i in range(1, 13)
        ]
    }
    profile, probe = _profile(rows)
    assert profile.best("orders").columns == ("order_id",)
    assert probe.combo_checks == 0


def test_three_columns_when_no_pair_is_unique():
    # One sale per store, product and day; every pair repeats.
    rows = {
        "sales": [
            {"store_id": s, "product_id": p, "sale_date": f"2026-01-0{d}", "units": "1"}
            for s in (1, 2)
            for p in (1, 2)
            for d in (1, 2, 3)
        ]
    }
    profile, _ = _profile(rows)
    assert profile.best("sales").columns == ("store_id", "product_id", "sale_date")
    assert "these 3 columns together are non-null and unique over every row" in (
        profile.best("sales").reasons
    )

    pairs_only, _ = _profile(rows, max_key_columns=2)
    assert pairs_only.candidates["sales"] == []
    assert pairs_only.searched["sales"] == (
        "no single column, and no pair of these columns, is non-null and unique: "
        "store_id, product_id, sale_date"
    )


def test_the_no_key_reason_says_what_was_searched():
    rows = {"notes": [{"author": "a", "text": "same"}, {"author": "a", "text": "same"}]}
    draft = draft_key_overlay(_schema(rows), _RowsProbe(rows))
    reason = draft.no_key_proposed["notes"]
    assert reason.startswith(
        "no single column is non-null and unique, and no combination was tried"
    )
    assert reason.endswith("this table has: none")


def test_a_search_cut_short_is_reported_not_called_keyless():
    # Five identifiers, ten pairs; only the last pair is unique.
    rows = {
        "wide": [
            {"a_id": 0, "b_id": 0, "c_id": 0, "d_id": i // 4, "e_id": i % 4} for i in range(16)
        ]
    }
    profile, _ = _profile(rows, max_pair_checks=6)
    assert "wide" not in profile.candidates
    assert "at 6 of 10 combinations of 2 columns" in profile.not_evaluated["wide"]

    found, _ = _profile(rows, max_pair_checks=10)
    assert found.best("wide").columns == ("d_id", "e_id")


def test_a_numbered_copy_owns_its_originals_key():
    # order_line_2 is a copy of order_line: OrderLineID is its own key, not a
    # reference to order_line that a combination should beat.
    lines = [{"OrderLineID": f"L{i}", "OrderID": f"O{i // 2}", "Qty": str(i)} for i in range(12)]
    profile, probe = _profile({"order_line": lines, "order_line_2": lines})
    best = profile.best("order_line_2")
    assert best is not None and best.columns == ("OrderLineID",)
    assert "named after its table (order_line_2 -> OrderLineID)" in best.reasons
    assert probe.combo_checks == 0


def test_equal_scores_go_to_the_earlier_column():
    # Neither name says "key", and both score 0.55: first column for one, integer type
    # for the other. The first column is the usual place for a key; this used to go
    # to whichever name sorted first.
    rows = {"alberta": [{"ModYearReg": f"M{i}", "AB UnitSold": str(i)} for i in range(12)]}
    ranked = _profile(rows)[0].candidates["alberta"]
    assert [k.columns for k in ranked][0] == ("ModYearReg",)


def test_a_partition_owns_its_parents_key():
    # Pagila's payment_p2022_01 is a monthly partition of payment.
    rows = {
        "payment": [{"payment_id": i, "customer_id": i % 4} for i in range(12)],
        "customer": [{"customer_id": i, "name": f"c{i}"} for i in range(4)],
        "payment_p2022_01": [{"payment_id": i, "customer_id": i % 4} for i in range(12)],
    }
    best = _profile(rows)[0].best("payment_p2022_01")
    assert best is not None and best.columns == ("payment_id",)
    assert "named after its table (payment_p2022_01 -> payment_id)" in best.reasons


def test_a_unique_first_column_without_a_key_name_is_not_displaced_by_a_pair():
    # `sku` leads the table and is unique; `(category_id, supplier_id)` happens to be
    # unique in these twelve rows too. The search must not run past `sku` to the pair.
    rows = {
        "products": [
            {"sku": f"SKU-{i:03}", "category_id": i % 4, "supplier_id": i // 4, "name": f"p{i}"}
            for i in range(12)
        ],
        "categories": [{"category_id": i} for i in range(4)],
        "suppliers": [{"supplier_id": i} for i in range(3)],
    }
    profile, _ = _profile(rows, tables=["products"])
    assert profile.best("products").columns == ("sku",)
    assert all(len(k.columns) == 1 for k in profile.candidates["products"])


def test_a_calendar_keeps_its_date_beside_month_and_week_numbers():
    # `Month Number` and `Week Number` end like identifiers but are parts of the date.
    # Paired with the unique `Date` they make a superkey of it, not a key.
    import datetime as dt

    days = [dt.date(2025, 1, 1) + dt.timedelta(d) for d in range(365)]
    rows = {
        "calendar": [
            {
                "Date": d.isoformat(),
                "Year": str(d.year),
                "Month Number": str(d.month),
                "Week Number": str(d.isocalendar()[1]),
            }
            for d in days
        ]
    }
    profile, _ = _profile(rows)
    assert profile.best("calendar").columns == ("Date",)


def test_a_numbered_copy_of_an_identifier_is_an_identifier():
    # BIRD's toxicology `connected` lists each bond from both ends, keyed by
    # (atom_id, atom_id2). `atom_id2` ends in a number, not `_id`, so it was never
    # tried, and the search settled on (atom_id, bond_id), unique here too (#135).
    bonds = [(f"A{i}", f"A{i + 1}", f"B{i}") for i in range(8)]
    rows = {
        "connected": [
            {"atom_id": a, "atom_id2": b, "bond_id": bond}
            for x, y, bond in bonds
            for a, b in ((x, y), (y, x))
        ],
        "atom": [{"atom_id": f"A{i}"} for i in range(9)],
        "bond": [{"bond_id": f"B{i}"} for i in range(8)],
    }
    profile, _ = _profile(rows, tables=["connected"])
    assert profile.best("connected").columns == ("atom_id", "atom_id2")
