"""The draft can run the value search (#114).

``draft_key_overlay`` is how a source with no declared keys gets keys at all, and the
value search -- keys whose name says nothing about the target -- needs those keys as
targets. The draft called FK inference with no options, so the search could not be
turned on there; and its 0.6 confidence cut-off would have dropped every find anyway,
because a key found by values always scores 0.5. An in-memory probe stands in for a
database and doubles as the sampler.
"""

from __future__ import annotations

from typing import Optional, Sequence

from relational_schema_analyzer.fk_inference import InferenceOptions
from relational_schema_analyzer.key_profiling import draft_key_overlay
from relational_schema_analyzer.types import Column, PhysicalSchema, Table

SEARCH = InferenceOptions(search_by_values=True)


class _RowsProbe:
    """A KeyProbe over rows held in memory, and a value sampler over the same rows."""

    limit = 10_000

    def __init__(self, rows: dict[str, list[dict]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, str, str, str]] = []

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

    def __call__(self, table: str, column: str, ftable: str, fcolumn: str) -> float:
        self.calls.append((table, column, ftable, fcolumn))
        vals = {r[column] for r in self.rows[table] if r[column] is not None}
        targets = {r[fcolumn] for r in self.rows[ftable]}
        return len(vals & targets) / len(vals) if vals else 0.0


def _rows() -> dict[str, list[dict]]:
    return {
        "employee": [{"employee_id": i, "name": f"e{i % 5}"} for i in range(1, 21)],
        # support_rep holds employee ids; its name says nothing about the employee table.
        "customer": [{"customer_id": 100 + i, "support_rep": 1 + i % 20} for i in range(1, 31)],
        # customer_id is found by name.
        "orders": [{"order_id": 1000 + i, "customer_id": 101 + i % 30} for i in range(1, 41)],
    }


def _schema(rows: dict[str, list[dict]]) -> PhysicalSchema:
    return PhysicalSchema(
        tables={
            name: Table(
                name=name,
                columns=[
                    Column(name=c, data_type="VARCHAR" if c == "name" else "INTEGER")
                    for c in data[0]
                ],
            )
            for name, data in rows.items()
        }
    )


def _fks(draft) -> dict[tuple[str, tuple[str, ...]], dict]:
    return {
        (t, tuple(f["columns"])): f
        for t, spec in draft.overlay["tables"].items()
        for f in spec.get("foreignKeys", [])
    }


def test_the_draft_proposes_a_key_found_by_values_when_asked():
    rows = _rows()
    probe = _RowsProbe(rows)
    draft = draft_key_overlay(_schema(rows), probe, sampler=probe, fk_options=SEARCH)
    fk = _fks(draft)[("customer", ("support_rep",))]
    assert fk["references"] == {"table": "employee", "columns": ["employee_id"]}
    assert fk["comment"].startswith("Inferred (confidence 0.50, value_overlap): found by values")
    (found,) = [f for f in draft.foreign_keys if f.method == "value_overlap"]
    assert (found.table, found.columns, found.foreign_table) == (
        "customer",
        ["support_rep"],
        "employee",
    )


def test_without_options_the_draft_does_not_search_by_values():
    rows = _rows()
    probe = _RowsProbe(rows)
    draft = draft_key_overlay(_schema(rows), probe, sampler=probe)
    assert ("customer", ("support_rep",)) not in _fks(draft)
    assert not any(call[:2] == ("customer", "support_rep") for call in probe.calls)


def test_name_matches_are_unchanged_by_the_search():
    rows = _rows()
    probe = _RowsProbe(rows)
    plain = draft_key_overlay(_schema(rows), probe, sampler=probe)
    searched = draft_key_overlay(_schema(rows), _RowsProbe(rows), sampler=probe, fk_options=SEARCH)
    by_name = {k: v for k, v in _fks(searched).items() if "value_overlap" not in v["comment"]}
    assert by_name == _fks(plain)
    assert ("orders", ("customer_id",)) in by_name
    assert plain.primary_keys.keys() == searched.primary_keys.keys()


def test_the_confidence_cut_off_still_applies_to_name_matches_only():
    rows = _rows()
    probe = _RowsProbe(rows)
    draft = draft_key_overlay(
        _schema(rows), probe, sampler=probe, fk_options=SEARCH, min_fk_confidence=1.01
    )
    assert set(_fks(draft)) == {("customer", ("support_rep",))}


def test_without_a_sampler_the_search_finds_nothing_and_the_draft_still_loads():
    rows = _rows()
    draft = draft_key_overlay(_schema(rows), _RowsProbe(rows), fk_options=SEARCH)
    assert ("customer", ("support_rep",)) not in _fks(draft)
    assert ("orders", ("customer_id",)) in _fks(draft)
