"""References between two tables keyed by the same columns (#122).

A table's lone key was never tried as a reference, so a one-to-one extension, a subtype
or one slice of a combined table never got its link; and for two tables keyed by the
same column pair, the composite pass kept both directions even when the values said
which way it goes. Values now decide both. Without them nothing changes: the name alone
cannot tell ``customer_details -> customers`` from ``rental_archive -> rental``.
"""

from __future__ import annotations

from typing import Optional

from relational_schema_analyzer.fk_inference import InferenceOptions, infer_foreign_keys
from relational_schema_analyzer.types import Column, Schema, Table


def _table(name: str, rows: list[dict], key: list[str]) -> Table:
    return Table(
        name=name,
        columns=[
            Column(name=c, data_type="integer", is_nullable=False, is_primary_key=c in key)
            for c in rows[0]
        ],
        primary_key=key,
    )


def _fixture(tables: dict[str, tuple[list[dict], list[str]]]):
    """A schema, and a sampler over the same rows: the share of local values found there."""
    schema = Schema(tables={n: _table(n, rows, key) for n, (rows, key) in tables.items()})

    def sampler(table: str, column: str, foreign: str, foreign_column: str) -> Optional[float]:
        local = {r[column] for r in tables[table][0]}
        other = {r[foreign_column] for r in tables[foreign][0]}
        return len(local & other) / len(local) if local else None

    return schema, sampler


def _links(found) -> set[tuple[str, tuple[str, ...], str]]:
    return {(c.table, tuple(c.columns), c.foreign_table) for c in found}


# Three slices of one combined table, each keyed by the same code.
_COMBINED = [{"region_code": i, "units": i * 3} for i in range(1, 61)]
_SLICES = {
    f"region_{n}": (
        [{"region_code": i, "units": i} for i in range(n * 10 - 9, n * 10 + 1)],
        ["region_code"],
    )
    for n in range(1, 4)
}


def test_a_slice_keyed_like_the_combined_table_points_at_it():
    schema, sampler = _fixture({"combined": (_COMBINED, ["region_code"]), **_SLICES})
    links = _links(infer_foreign_keys(schema, sampler=sampler))
    for n in range(1, 4):
        assert (f"region_{n}", ("region_code",), "combined") in links
    # Not the other way (the combined table holds every slice's codes, not one slice's),
    # and not between slices (no code in common).
    assert not any(t == "combined" and f.startswith("region_") for t, _, f in links)
    assert not any(t.startswith("region_") and f.startswith("region_") for t, _, f in links)


def test_the_evidence_says_why_the_direction_was_chosen():
    schema, sampler = _fixture({"combined": (_COMBINED, ["region_code"]), **_SLICES})
    found = [c for c in infer_foreign_keys(schema, sampler=sampler) if c.table == "region_1"]
    assert any("shares its key with 'combined'" in e for e in found[0].evidence)


def test_without_values_a_lone_key_is_left_alone():
    schema, _ = _fixture({"combined": (_COMBINED, ["region_code"]), **_SLICES})
    assert not any(c.table.startswith("region_") for c in infer_foreign_keys(schema))


def test_a_key_named_after_its_own_table_stays_the_referenced_side():
    rows = [{"customer_id": i, "score": i} for i in range(1, 11)]
    schema, sampler = _fixture(
        {"customer": (rows, ["customer_id"]), "customer_2": (rows, ["customer_id"])}
    )
    assert not _links(infer_foreign_keys(schema, sampler=sampler))


def test_a_generic_key_name_is_never_a_shared_key():
    rows = [{"id": i, "score": i} for i in range(1, 11)]
    schema, sampler = _fixture({"a": (rows, ["id"]), "b": (rows[:5], ["id"])})
    assert not _links(infer_foreign_keys(schema, sampler=sampler))


def test_a_one_to_one_extension_points_at_its_parent():
    schema, sampler = _fixture(
        {
            "customers": ([{"customer_id": i, "age": i} for i in range(1, 21)], ["customer_id"]),
            "customer_details": (
                [{"customer_id": i, "pref": i} for i in range(1, 11)],
                ["customer_id"],
            ),
        }
    )
    assert _links(infer_foreign_keys(schema, sampler=sampler)) == {
        ("customer_details", ("customer_id",), "customers")
    }


# Two tables keyed by (student_id, subject_id); `attendance` holds a subset of the pairs.
_GRADES = [
    {"student_id": s, "subject_id": j, "grade": s + j} for s in range(1, 5) for j in range(1, 6)
]
_ATTENDANCE = [{"student_id": s, "subject_id": j, "hours": 3} for s in (1, 2) for j in (1, 2, 3)]
_PAIR_KEY = ["student_id", "subject_id"]


def test_a_composite_shared_key_keeps_only_the_direction_the_values_support():
    schema, sampler = _fixture(
        {"grades": (_GRADES, _PAIR_KEY), "attendance": (_ATTENDANCE, _PAIR_KEY)}
    )
    links = _links(infer_foreign_keys(schema, sampler=sampler))
    assert ("attendance", ("student_id", "subject_id"), "grades") in links
    assert ("grades", ("student_id", "subject_id"), "attendance") not in links


def test_without_values_a_composite_shared_key_is_proposed_both_ways_as_before():
    schema, _ = _fixture({"grades": (_GRADES, _PAIR_KEY), "attendance": (_ATTENDANCE, _PAIR_KEY)})
    links = _links(infer_foreign_keys(schema))
    assert ("attendance", ("student_id", "subject_id"), "grades") in links
    assert ("grades", ("student_id", "subject_id"), "attendance") in links


def test_the_same_values_on_both_sides_keep_both_and_say_so():
    schema, sampler = _fixture(
        {"grades": (_GRADES, _PAIR_KEY), "marks": ([dict(r) for r in _GRADES], _PAIR_KEY)}
    )
    found = [
        c
        for c in infer_foreign_keys(schema, sampler=sampler)
        if {c.table, c.foreign_table} == {"grades", "marks"}
    ]
    assert {c.table for c in found} == {"grades", "marks"}
    assert all(
        any("the data cannot say which way it points" in e for e in c.evidence) for c in found
    )


def test_more_tables_keyed_alike_than_the_per_column_limit_are_all_compared():
    # Six slices beside the combined table: the usual three-candidate cut, made before
    # sampling, would keep whichever three tables come first and could drop `combined`.
    slices = {
        f"a{n}_slice": (
            [{"region_code": i} for i in range(n * 10 - 9, n * 10 + 1)],
            ["region_code"],
        )
        for n in range(1, 7)
    }
    schema, sampler = _fixture({**slices, "zz_combined": (_COMBINED, ["region_code"])})
    links = _links(infer_foreign_keys(schema, sampler=sampler, options=InferenceOptions()))
    assert ("a1_slice", ("region_code",), "zz_combined") in links


def test_three_tables_holding_the_same_key_values_get_no_link():
    # Three extensions of one customer set, with no customers table: each would point at
    # each of the others, six links that say nothing about direction.
    tables = {
        name: ([{"customer_id": i, f"{name}_x": i} for i in range(1, 21)], ["customer_id"])
        for name in ("customer_profile", "customer_prefs", "customer_scores")
    }
    schema, sampler = _fixture(tables)
    assert _links(infer_foreign_keys(schema, sampler=sampler)) == set()


def test_summaries_keyed_by_a_period_do_not_point_at_each_other():
    # Revenue per year beside orders per year: the same years, not a reference.
    years = range(2015, 2025)
    tables = {
        name: ([{"Year": y, f"{name}_total": y * k} for y in years], ["Year"])
        for k, name in enumerate(("revenue", "orders"), 1)
    }
    schema, sampler = _fixture(tables)
    assert _links(infer_foreign_keys(schema, sampler=sampler)) == set()


def test_a_code_that_contains_a_period_word_is_still_a_shared_key():
    # `ModYearReg` runs model, year and region together; slices keyed by it point at the
    # combined table as any shared key does.
    combined = [{"ModYearReg": i, "units": i * 3} for i in range(1, 31)]
    slice_ = [{"ModYearReg": i, "units": i} for i in range(1, 11)]
    schema, sampler = _fixture(
        {"append1": (combined, ["ModYearReg"]), "alberta": (slice_, ["ModYearReg"])}
    )
    assert ("alberta", ("ModYearReg",), "append1") in _links(
        infer_foreign_keys(schema, sampler=sampler)
    )
