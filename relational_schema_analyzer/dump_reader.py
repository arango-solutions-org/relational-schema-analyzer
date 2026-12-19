"""CSV dump reader (polars-backed).

Lifted from ``r2g/src/r2g/input/dump_reader.py``. Used by the CSV connector to
introspect column names/types and (optionally) stream rows. Requires the ``csv``
extra (``polars``).
"""
from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any, Dict, Generator, Optional

import polars as pl

from .log import get_logger

logger = get_logger(__name__)


_DUPLICATE_SUFFIX = re.compile(r"_duplicated_\d+")


def header_corrections(
    path: str | Path, separator: str = ",", has_header: bool = True
) -> Optional[tuple[list[str], list[str]]]:
    """The file's column names, when Polars would read them wrongly (#132).

    In CSV a quoted field writes one ``"`` as ``""``. Polars undoes that in
    values but not in the header: the quoted header field ``odd ""name""``
    becomes that column name, doubled quotes and all, instead of
    ``odd "name"``. This reads the header row with Python's ``csv`` module and
    corrects each Polars name in place, keeping the ``_duplicated_<n>`` suffix
    Polars gives a repeated name.

    Returns ``(polars_names, names)``, Polars's names and the correct ones in
    file order, or ``None`` when there is nothing to correct: no header, no
    quote in it, or a header the two readers do not agree on field by field.
    Most callers want :func:`header_names`.
    """
    if not has_header:
        return None
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            fields = next(csv.reader(handle, delimiter=separator), None)
    except (OSError, UnicodeDecodeError, csv.Error):
        return None
    if not fields or not any('"' in field for field in fields):
        return None
    try:
        polars_names = pl.read_csv(
            str(path), separator=separator, has_header=True, n_rows=0
        ).columns
    except Exception:  # noqa: BLE001 - let the caller's own read report the file's problem
        return None
    if len(polars_names) != len(fields):
        return None
    names = []
    for polars_name, field in zip(polars_names, fields):
        escaped = field.replace('"', '""')
        if escaped != field and polars_name.startswith(escaped):
            rest = polars_name[len(escaped) :]
            if not rest or _DUPLICATE_SUFFIX.fullmatch(rest):
                names.append(field + rest)
                continue
        names.append(polars_name)
    if names == polars_names:
        return None
    if len(set(names)) != len(names):
        # A corrected name now matches another column's name; Polars cannot
        # take duplicate names, so its own (escaped) names are the safe choice.
        logger.warning("csv_header_names_collide", path=str(path))
        return None
    return polars_names, names


def header_names(
    path: str | Path, separator: str = ",", has_header: bool = True
) -> Optional[list[str]]:
    """The names to pass to Polars as ``new_columns`` for this file (#132).

    ``None`` when there is nothing to correct, which is Polars's own default,
    so a caller can always pass the result. Every Polars read of a CSV in RSA
    must use it, or the schema and the samplers would name the same column
    differently. See :func:`header_corrections`.
    """
    fix = header_corrections(path, separator, has_header)
    return fix[1] if fix else None


class DumpReader:
    def __init__(self, file_path: str, delimiter: str = ",", has_header: bool = True):
        self.file_path = Path(file_path)
        self.delimiter = delimiter
        self.has_header = has_header

    def _csv_path(self) -> str:
        return str(self.file_path)

    def _polars_csv_kwargs(self) -> dict[str, Any]:
        return {
            "separator": self.delimiter,
            "has_header": self.has_header,
            "new_columns": header_names(self.file_path, self.delimiter, self.has_header),
        }

    def read_dataframe(self) -> pl.DataFrame:
        if not self.file_path.exists():
            raise FileNotFoundError(f"Dump file not found: {self.file_path}")
        try:
            return pl.read_csv(self._csv_path(), **self._polars_csv_kwargs())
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
