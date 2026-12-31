from __future__ import annotations

from pathlib import Path

import pytest

from relational_schema_analyzer import create_connector
from relational_schema_analyzer.connectors.csv_source import CsvConnector


@pytest.fixture
def csv_dir(tmp_path: Path) -> Path:
    (tmp_path / "customers.csv").write_text(
        "id,name,age,is_premium,balance\n"
        "1,Alice,30,true,12.50\n"
        "2,Bob,25,false,0.00\n",
        encoding="utf-8",
    )
    (tmp_path / "orders.csv").write_text(
        "id,customer_id,total\n"
        "10,1,99.99\n"
        "11,2,5.00\n",
        encoding="utf-8",
    )
    (tmp_path / "notes.md").write_text("ignore me", encoding="utf-8")
    return tmp_path


class TestCsvGetSchema:
    def test_discovers_one_table_per_file(self, csv_dir):
        schema = CsvConnector(str(csv_dir)).get_schema()
        assert set(schema.tables) == {"customers", "orders"}

    def test_infers_column_types(self, csv_dir):
        schema = CsvConnector(str(csv_dir)).get_schema()
        cols = {c.name: c.data_type for c in schema.tables["customers"].columns}
        assert cols["id"] == "integer"
        assert cols["name"] == "text"
        assert cols["age"] == "integer"
        assert cols["is_premium"] == "boolean"
        assert cols["balance"] == "double precision"

    def test_id_column_becomes_primary_key(self, csv_dir):
        schema = CsvConnector(str(csv_dir)).get_schema()
        customers = schema.tables["customers"]
        assert customers.primary_key == ["id"]
        id_col = next(c for c in customers.columns if c.name == "id")
        assert id_col.is_primary_key is True
        assert id_col.is_nullable is False

    def test_missing_directory_raises(self, tmp_path):
        with pytest.raises(RuntimeError, match="not found"):
            CsvConnector(str(tmp_path / "nope")).get_schema()

    def test_empty_directory_raises(self, tmp_path):
        with pytest.raises(RuntimeError, match="No CSV"):
            CsvConnector(str(tmp_path)).get_schema()


@pytest.mark.parametrize(
    ("params", "marker", "dtype", "missing"),
    [
        ({}, r"\N", "integer", None),
        ({"null_values": "MISSING"}, "MISSING", "integer", None),
        ({"null_values": []}, r"\N", "text", r"\N"),
    ],
)
def test_csv_null_values_apply_to_both_schema_and_rows(tmp_path, params, marker, dtype, missing):
    (tmp_path / "orders.csv").write_text(f"id,customer_id\n10,1\n11,{marker}\n12,2\n", encoding="utf-8")
    connector = create_connector("csv", str(tmp_path), source_params=params)
    customer_id = connector.get_schema().tables["orders"].columns[1]
    assert customer_id.data_type == dtype
    with connector.open_session() as session:
        assert session.count_rows("orders") == 3
        assert list(session.stream_rows("orders"))[1]["customer_id"] == missing


def test_csv_rejects_non_string_null_markers(tmp_path):
    with pytest.raises(ValueError, match="null_values.*string"):
        create_connector("csv", str(tmp_path), source_params={"null_values": [1]})


class TestCsvSession:
    def test_count_rows(self, csv_dir):
        with CsvConnector(str(csv_dir)).open_session() as sess:
            assert sess.count_rows("customers") == 2
            assert sess.count_rows("orders") == 2

    def test_stream_rows_yields_typed_dicts(self, csv_dir):
        with CsvConnector(str(csv_dir)).open_session() as sess:
            rows = list(sess.stream_rows("customers"))
        assert len(rows) == 2
        assert rows[0]["id"] == 1
        assert rows[0]["name"] == "Alice"
        assert rows[0]["is_premium"] is True

    def test_dump_table_to_csv(self, csv_dir, tmp_path):
        out = tmp_path / "out" / "customers.csv"
        with CsvConnector(str(csv_dir)).open_session() as sess:
            n = sess.dump_table_to_csv("customers", out)
        assert n == 2
        assert out.exists()
        assert "Alice" in out.read_text(encoding="utf-8")

    def test_unknown_table_raises(self, csv_dir):
        with CsvConnector(str(csv_dir)).open_session() as sess:
            with pytest.raises(RuntimeError, match="No CSV file for table"):
                sess.count_rows("missing")


class TestCsvDelimiter:
    def test_tsv_support(self, tmp_path):
        (tmp_path / "t.tsv").write_text("a\tb\n1\t2\n", encoding="utf-8")
        schema = CsvConnector(str(tmp_path), delimiter="\t").get_schema()
        assert set(c.name for c in schema.tables["t"].columns) == {"a", "b"}


class TestCsvPrimaryKeyHeuristic:
    def test_table_prefixed_id_becomes_pk(self, tmp_path):
        # No bare `id` column; key is `customer_id`.
        (tmp_path / "customers.csv").write_text(
            "customer_id,name\n1,Alice\n2,Bob\n", encoding="utf-8"
        )
        schema = CsvConnector(str(tmp_path)).get_schema()
        t = schema.tables["customers"]
        assert t.primary_key == ["customer_id"]
        col = next(c for c in t.columns if c.name == "customer_id")
        assert col.is_primary_key is True
        assert col.is_nullable is False

    def test_plural_table_singularized_for_key(self, tmp_path):
        # `categories` → singular `category` → `category_id`.
        (tmp_path / "categories.csv").write_text(
            "category_id,label\n1,A\n2,B\n", encoding="utf-8"
        )
        schema = CsvConnector(str(tmp_path)).get_schema()
        assert schema.tables["categories"].primary_key == ["category_id"]

    def test_bare_id_preferred_over_prefixed(self, tmp_path):
        (tmp_path / "customers.csv").write_text(
            "id,customer_id\n1,100\n2,200\n", encoding="utf-8"
        )
        assert CsvConnector(str(tmp_path)).get_schema().tables["customers"].primary_key == ["id"]

    def test_non_unique_candidate_is_not_marked(self, tmp_path):
        # `id` repeats → not a real key, so no PK is detected.
        (tmp_path / "events.csv").write_text(
            "id,kind\n1,a\n1,b\n2,c\n", encoding="utf-8"
        )
        assert CsvConnector(str(tmp_path)).get_schema().tables["events"].primary_key == []

    def test_header_only_file_falls_back_to_name_match(self, tmp_path):
        (tmp_path / "customers.csv").write_text("customer_id,name\n", encoding="utf-8")
        assert (
            CsvConnector(str(tmp_path)).get_schema().tables["customers"].primary_key
            == ["customer_id"]
        )

    def test_no_key_like_column_yields_no_pk(self, tmp_path):
        (tmp_path / "logs.csv").write_text("msg,level\nhi,info\n", encoding="utf-8")
        assert CsvConnector(str(tmp_path)).get_schema().tables["logs"].primary_key == []


class TestCsvBaseDirJail:
    """R2G_CSV_BASE_DIR confines CSV sources to a trusted tree (opt-in)."""

    def test_unset_allows_any_directory(self, csv_dir, monkeypatch):
        monkeypatch.delenv("R2G_CSV_BASE_DIR", raising=False)
        # No jail configured -> behaves exactly as before.
        schema = CsvConnector(str(csv_dir)).get_schema()
        assert "customers" in schema.tables

    def test_inside_base_dir_allowed(self, tmp_path, monkeypatch):
        base = tmp_path / "trusted"
        sub = base / "src"
        sub.mkdir(parents=True)
        (sub / "t.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        monkeypatch.setenv("R2G_CSV_BASE_DIR", str(base))
        schema = CsvConnector(str(sub)).get_schema()
        assert "t" in schema.tables

    def test_base_dir_itself_allowed(self, tmp_path, monkeypatch):
        base = tmp_path / "trusted"
        base.mkdir()
        (base / "t.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        monkeypatch.setenv("R2G_CSV_BASE_DIR", str(base))
        assert "t" in CsvConnector(str(base)).get_schema().tables

    def test_outside_base_dir_rejected(self, tmp_path, monkeypatch):
        from relational_schema_analyzer.connectors.csv_source import CsvSourceError

        base = tmp_path / "trusted"
        base.mkdir()
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        monkeypatch.setenv("R2G_CSV_BASE_DIR", str(base))
        with pytest.raises(CsvSourceError, match="outside the allowed base"):
            CsvConnector(str(outside))

    def test_traversal_escape_rejected(self, tmp_path, monkeypatch):
        from relational_schema_analyzer.connectors.csv_source import CsvSourceError

        base = tmp_path / "trusted"
        base.mkdir()
        monkeypatch.setenv("R2G_CSV_BASE_DIR", str(base))
        with pytest.raises(CsvSourceError):
            # ../.. climbs out of the jail even though it is written relative to it
            CsvConnector(str(base / ".." / ".." / "etc"))

    def test_session_also_jailed(self, tmp_path, monkeypatch):
        from relational_schema_analyzer.connectors.csv_source import CsvSession, CsvSourceError

        base = tmp_path / "trusted"
        base.mkdir()
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        monkeypatch.setenv("R2G_CSV_BASE_DIR", str(base))
        with pytest.raises(CsvSourceError):
            CsvSession(str(outside))


@pytest.mark.parametrize("marker", [r"\N", ""])
@pytest.mark.parametrize("late_row", [151, 1501])
@pytest.mark.parametrize(("late_value", "dtype", "value"), [("3.5", "double precision", 3.5), ("A12", "text", "A12")])
def test_csv_schema_and_stream_infer_type_from_entire_file(tmp_path, marker, late_row, late_value, dtype, value):
    rows = ["1"] * late_row
    rows[1] = marker
    rows[-1] = late_value
    (tmp_path / "orders.csv").write_text(
        "id,customer_id\n" + "".join(f"{i},{v}\n" for i, v in enumerate(rows, 1)), encoding="utf-8"
    )
    connector = CsvConnector(str(tmp_path))
    assert connector.get_schema().tables["orders"].columns[1].data_type == dtype
    with connector.open_session() as session:
        assert session.count_rows("orders") == late_row
        actual = list(session.stream_rows("orders"))
        assert len(actual) == late_row
        assert actual[1]["customer_id"] is None
        assert actual[-1]["customer_id"] == value


@pytest.mark.parametrize("header", [True, False])
def test_csv_dump_normalizes_null_without_coercing_text(tmp_path, header):
    import csv

    source = tmp_path / "source"
    source.mkdir()
    (source / "orders.tsv").write_text("id\tzip\tnote\n001\t00123\tMISSING\n002\t\\N\t\"a,b\"\n", encoding="utf-8")
    connector = CsvConnector(str(source), delimiter="\t", null_values=(r"\N", "MISSING"))
    out = tmp_path / "out.csv"
    with connector.open_session() as session:
        assert session.dump_table_to_csv("orders", out, header=header) == 2
    with out.open(newline="", encoding="utf-8") as stream:
        expected = [["001", "00123", ""], ["002", "", "a,b"]]
        assert list(csv.reader(stream)) == ([["id", "zip", "note"]] if header else []) + expected


def test_csv_dump_with_no_markers_and_no_header_preserves_literal_values(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "orders.csv").write_text("001,\\N\n002,003\n", encoding="utf-8")
    connector = CsvConnector(str(source), has_header=False, null_values=())
    out = tmp_path / "out.csv"
    with connector.open_session() as session:
        assert session.dump_table_to_csv("orders", out, header=False) == 2
    assert out.read_text(encoding="utf-8") == "001,\\N\n002,003\n"
