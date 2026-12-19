"""A CSV header's doubled quote is one quote in the column name (#132).

In CSV a quoted field writes one ``"`` as ``""``. Polars undoes that in values
but not in the header, so RSA named the column ``odd ""name""``. Every RSA
reader of a CSV file must give the name as the file means it, and all of them
must agree, or the samplers cannot find the columns the schema reports.
"""
from __future__ import annotations

import pytest

pytest.importorskip("polars")

from relational_schema_analyzer.connectors.csv_source import CsvConnector, CsvSession  # noqa: E402
from relational_schema_analyzer.dump_reader import DumpReader, header_names  # noqa: E402
from relational_schema_analyzer.fk_inference import CsvValueSampler  # noqa: E402

ODD = 'odd "name"'
# The header as a file writes it: the field is quoted and its quote doubled.
ODD_CSV = '"odd ""name"""'


def _write(folder, name: str, text: str, encoding: str = "utf-8"):
    path = folder / name
    path.write_bytes(text.encode(encoding))
    return path


# ── The helper ──────────────────────────────────────────────────────


def test_a_doubled_quote_in_the_header_is_one_quote(tmp_path):
    path = _write(tmp_path, "t.csv", f"id,{ODD_CSV},plain\n1,a,x\n")
    assert header_names(path) == ["id", ODD, "plain"]


def test_nothing_to_correct_gives_none(tmp_path):
    """``None`` is Polars's own default, so a plain file reads exactly as before."""
    plain = _write(tmp_path, "plain.csv", "id,name\n1,a\n")
    assert header_names(plain) is None
    assert header_names(plain, has_header=False) is None


def test_no_header_row_is_left_alone(tmp_path):
    path = _write(tmp_path, "t.csv", f"{ODD_CSV},b\n1,2\n")
    assert header_names(path, has_header=False) is None


def test_a_repeated_name_keeps_the_suffix_polars_gives_it(tmp_path):
    path = _write(tmp_path, "t.csv", f"{ODD_CSV},a,a,{ODD_CSV}\n1,2,3,4\n")
    assert header_names(path) == [ODD, "a", "a_duplicated_0", f"{ODD}_duplicated_0"]


def test_a_doubled_quote_outside_quotes_is_kept(tmp_path):
    """Only a quoted field escapes quotes; ``a""b`` unquoted means two quote characters."""
    path = _write(tmp_path, "t.csv", 'id,a""b\n1,2\n')
    assert header_names(path) is None


def test_other_delimiters_byte_order_marks_and_line_breaks(tmp_path):
    semi = _write(tmp_path, "semi.csv", f"id;{ODD_CSV}\n1;2\n")
    assert header_names(semi, separator=";") == ["id", ODD]
    bom = _write(tmp_path, "bom.csv", f"\ufeffid,{ODD_CSV}\n1,2\n")
    assert header_names(bom) == ["id", ODD]
    broken = _write(tmp_path, "nl.csv", 'id,"two ""line""\nname"\n1,2\n')
    assert header_names(broken) == ["id", 'two "line"\nname']


def test_a_correction_that_would_repeat_a_name_falls_back_to_polars(tmp_path):
    """Polars cannot take two columns with one name, so its own names stand."""
    path = _write(tmp_path, "t.csv", '"a""b",a"b\n1,2\n')
    assert header_names(path) is None


def test_an_unreadable_or_missing_file_gives_none(tmp_path):
    assert header_names(tmp_path / "missing.csv") is None
    latin = _write(tmp_path, "latin.csv", f"id,{ODD_CSV},caf\u00e9\n1,2,3\n", encoding="latin-1")
    assert header_names(latin) is None


# ── Every reader gives the same, correct name ───────────────────────


@pytest.fixture
def folder(tmp_path):
    _write(tmp_path, "people.csv", f"id,{ODD_CSV},team\n1,x,10\n2,y,10\n3,x,20\n")
    _write(tmp_path, "teams.csv", f"{ODD_CSV}\nx\ny\nz\n")
    return tmp_path


def test_the_connector_reports_the_name(folder):
    schema = CsvConnector(str(folder)).get_schema()
    assert [c.name for c in schema.tables["people"].columns] == ["id", ODD, "team"]
    assert [c.name for c in schema.tables["teams"].columns] == [ODD]


def test_the_dump_reader_and_session_use_the_name(folder):
    reader = DumpReader(str(folder / "people.csv"))
    assert reader.read_dataframe().columns == ["id", ODD, "team"]
    assert reader.row_count() == 3
    rows = list(CsvSession(str(folder)).stream_rows("people"))
    assert rows[0] == {"id": 1, ODD: "x", "team": 10}


def test_the_sampler_finds_the_column_by_that_name(folder):
    sampler = CsvValueSampler(str(folder), limit=1000)
    assert sampler("people", ODD, "teams", ODD) == 1.0
    assert sampler.distinct_ratio("people", ODD) == pytest.approx(2 / 3)
    assert sampler.column_stats("people", [ODD], sample=False) == {ODD: (3, 3, 2)}
    assert sampler.combo_stats("people", ["id", ODD], sample=False) == (3, 3, 3)


def test_the_sampler_still_finds_a_column_by_its_old_name(folder):
    """A schema saved before #132, or r2g's own Polars reader, holds the escaped name."""
    old = 'odd ""name""'
    sampler = CsvValueSampler(str(folder), limit=1000)
    assert sampler("people", old, "teams", ODD) == 1.0
    assert sampler("people", ODD, "teams", old) == 1.0
    assert sampler.column_stats("people", ["id", old], sample=False) == {
        "id": (3, 3, 3),
        old: (3, 3, 2),
    }
    assert sampler.combo_stats("people", [old, "team"], sample=False) == (3, 3, 3)
    assert sampler.group_single_valued("people", [old], "team") is not None
