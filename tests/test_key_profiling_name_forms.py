"""Key names spelled with spaces or camelCase suffixes (#117).

Power BI exports and spreadsheets name keys ``Product Code``, ``ScheduleCode`` or
``Subject ID``. Read only as ``product_code`` / ``productId`` spellings, those got no
identifier credit, so a small lookup table's real key fell under ``min_pk_score``, and
``Subject ID`` was not seen as a reference to ``subjects``. The tables below are the
shapes from the issue; an in-memory probe stands in for a database.
"""

from __future__ import annotations

from typing import Optional, Sequence

from relational_schema_analyzer.key_profiling import draft_key_overlay, profile_primary_keys
from relational_schema_analyzer.types import Column, PhysicalSchema, Table


class _RowsProbe:
    """A KeyProbe over rows held in memory: ``{table: [ {column: value}, ... ]}``."""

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
        full = [tuple(r[c] for c in columns) for r in data if all(r[c] is not None for c in columns)]
        return len(data), len(full), len(set(full))

    # draft_key_overlay also uses the probe as its FK sampler; no overlap check here.
    def overlap(self, *a, **k):  # pragma: no cover - not reached without sample_overlap
        return None


def _table(name: str, rows: list[dict], types: dict[str, str]) -> Table:
    return Table(name=name, columns=[Column(name=c, data_type=types.get(c, "VARCHAR")) for c in rows[0]])


_ROWS = {
    # 4 rows: the identifier credit is what lifts the real key over the cut-off.
    "products": [
        {"Product Code": f"P{i}", "Description": f"thing {i}"} for i in range(4)
    ],
    "schedule": [{"ScheduleCode": f"S{i}", "Room": f"R{i}"} for i in range(7)],
    "subjects": [{"Subject ID": i, "Title": f"t{i}"} for i in range(1, 7)],
    # One row per subject today, so `Subject ID` is unique here by accident; it is a
    # reference to subjects, and the real key is (Student ID, Subject ID).
    "attendance": [
        {"Subject ID": s, "Student ID": s % 3, "Classes": 10 + s} for s in range(1, 13)
    ],
}
_TYPES = {"Subject ID": "INTEGER", "Student ID": "INTEGER", "Classes": "INTEGER"}


def _schema() -> PhysicalSchema:
    return PhysicalSchema(tables={n: _table(n, r, _TYPES) for n, r in _ROWS.items()})


def test_a_spaced_or_camel_case_key_name_is_an_identifier():
    profile = profile_primary_keys(_schema(), _RowsProbe(_ROWS))
    for table, key in (("products", "Product Code"), ("schedule", "ScheduleCode")):
        best = profile.best(table)
        assert best is not None and best.columns == (key,)
        assert "named like an identifier" in best.reasons


def test_the_spaced_key_of_a_tiny_lookup_table_clears_the_default_cut_off():
    # (0.5 + 0.15 identifier + 0.05 first column) x 0.5 for 4 rows = 0.35 >= 0.30.
    draft = draft_key_overlay(_schema(), _RowsProbe(_ROWS))
    assert draft.overlay["tables"]["products"]["primaryKey"] == ["Product Code"]
    assert draft.overlay["tables"]["schedule"]["primaryKey"] == ["ScheduleCode"]


def test_a_spaced_name_after_another_table_is_read_as_a_reference():
    profile = profile_primary_keys(_schema(), _RowsProbe(_ROWS))
    scored = {c.columns: c for c in profile.candidates["attendance"]}
    reasons = scored[("Subject ID",)].reasons
    assert any(r.startswith("named after another table (subjects)") for r in reasons)


def test_a_spaced_name_after_its_own_table_is_its_own_key():
    best = profile_primary_keys(_schema(), _RowsProbe(_ROWS)).best("subjects")
    assert best is not None and best.columns == ("Subject ID",)
    assert any(r.startswith("named after its table") for r in best.reasons)
