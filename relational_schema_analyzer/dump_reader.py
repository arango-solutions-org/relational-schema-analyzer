"""CSV dump reader (polars-backed).

Lifted from ``r2g/src/r2g/input/dump_reader.py``. Used by the CSV connector to
introspect column names/types and (optionally) stream rows. Requires the ``csv``
extra (``polars``).
"""
from __future__ import annotations

import csv
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Dict, Generator

import polars as pl

from .log import get_logger

logger = get_logger(__name__)


_DUPLICATE_SUFFIX = re.compile(r"_duplicated_\d+")


def header_renames(
    path: str | Path, separator: str = ",", has_header: bool = True
) -> dict[str, str]:
    """The renames that give a CSV file's columns their real names (#132).

    In CSV a quoted field writes one ``"`` as ``""``. Polars undoes that in
    values but not in the header: the quoted header field ``odd ""name""``
    becomes that column name, doubled quotes and all, instead of
    ``odd "name"``. This reads the header row with Python's ``csv`` module
    and maps each such Polars name to the real one, keeping the
    ``_duplicated_<n>`` suffix Polars gives a repeated name.

    Read with Polars's own names and rename the result. Renaming during the
    read with ``new_columns`` is not safe across Polars versions: on 1.44
    ``columns=`` and ``read_csv``'s ``schema_overrides`` match the old names,
    and on 2.2 ``columns=`` matches the new ones.

    Empty when there is nothing to rename: no header, no quote in it, a
    header the two readers split differently, or a rename that would give two
    columns one name. An unquoted ``a""b`` keeps both quotes, as CSV says.
    Every Polars read of a CSV in RSA must use it, or the schema and the
    samplers would name the same column differently.
    """
    if not has_header:
        return {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            fields = next(csv.reader(handle, delimiter=separator), None)
    except (OSError, UnicodeDecodeError, csv.Error):
        return {}
    if not fields or not any('"' in field for field in fields):
        return {}
    try:
        polars_names = pl.read_csv(
            str(path), separator=separator, has_header=True, n_rows=0
        ).columns
    except Exception:  # noqa: BLE001 - let the caller's own read report the file's problem
        return {}
    if len(polars_names) != len(fields):
        return {}
    renames: dict[str, str] = {}
    for polars_name, field in zip(polars_names, fields):
        escaped = field.replace('"', '""')
        if escaped != field and polars_name.startswith(escaped):
            rest = polars_name[len(escaped) :]
            if not rest or _DUPLICATE_SUFFIX.fullmatch(rest):
                renames[polars_name] = field + rest
    names = [renames.get(name, name) for name in polars_names]
    if len(set(names)) != len(names):
        # Polars cannot hold two columns with one name; its own names stand.
        logger.warning("csv_header_names_collide", path=str(path))
        return {}
    return renames


class DumpReader:
    def __init__(
        self, file_path: str, delimiter: str = ",", has_header: bool = True, *, null_values: Sequence[str] = ()
    ):
        self.file_path = Path(file_path)
        self.delimiter = delimiter
        self.has_header = has_header
        self.null_values = tuple(null_values)

    def _csv_path(self) -> str:
        return str(self.file_path)

    def _polars_csv_kwargs(self) -> dict[str, Any]:
        return {
            "separator": self.delimiter,
            "has_header": self.has_header,
            "infer_schema_length": None,
            "null_values": list(self.null_values) or None,
        }

    def read_dataframe(self) -> pl.DataFrame:
        if not self.file_path.exists():
            raise FileNotFoundError(f"Dump file not found: {self.file_path}")
        try:
            frame = pl.read_csv(self._csv_path(), **self._polars_csv_kwargs())
            renames = header_renames(self.file_path, self.delimiter, self.has_header)
            return frame.rename(renames) if renames else frame
        except Exception as e:
            logger.error("error_reading_dump", path=str(self.file_path), error=str(e))
            raise

    def row_count(self) -> int:
        if not self.file_path.exists():
            raise FileNotFoundError(f"Dump file not found: {self.file_path}")
        try:
            lf = pl.scan_csv(self._csv_path(), **self._polars_csv_kwargs())
            return int(lf.select(pl.len()).collect().item())
        except Exception as e:
            logger.error("error_counting_rows", path=str(self.file_path), error=str(e))
            raise

    def read_rows(self) -> Generator[Dict[str, Any], None, None]:
        df = self.read_dataframe()
        if self.has_header:
            for row in df.iter_rows(named=True):
                yield dict(row)
        else:
            for values in df.iter_rows(named=False):
                yield {str(i): val for i, val in enumerate(values)}
