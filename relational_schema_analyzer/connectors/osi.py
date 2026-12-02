"""Open Semantic Interchange (OSI, now Apache Ossie) source connector -> PhysicalSchema.

The second **data-catalog** source (DESIGN §9.3.1). Ossie is a vendor-agnostic,
YAML/JSON semantic-model spec (draft ``0.2.0.dev0``). We treat it as read-only *catalog*
metadata and map its structural constructs onto the physical model.

**Layout.** Two are read (#96): the current one, one model per document with
``version``, ``name`` and ``datasets`` at the top level (apache/ossie
``core-spec/ossie-schema.json``), and an older one with models under a top-level
``semantic_model:`` list. A document that yields no datasets is an error, never an
empty schema.

**Physical names, not business names.** A dataset's ``name`` and a field's ``name``
are the model's own identifiers, often business names (``free_and_reduced_price_meals_data``
for the table ``frpm``; ``creation_date`` for the column ``date``). The physical names
are elsewhere, and they are what a schema must carry for SQL to run against it:

    * the **table** is the last part of ``source`` ("db.schema.table"), quotes removed;
      a ``source`` that is a query, not a name, falls back to the dataset name;
    * the **column** is the field's ``expression`` when that is a bare column name,
      read from ``expression.sql``, ``expression.nonportable_dialects`` (current),
      ``expression.dialects`` (older) or a plain string (oldest). Any other expression
      is a computed field: it is kept under its field name and marked
      ``extra['osiComputed'] = True`` with ``extra['osiExpression']``.

A renamed table or column keeps the model's name in ``extra['osiName']``. Primary
keys, unique keys and relationships, which name *fields* and *datasets*, are
translated to the physical names.

Other mappings:

    * ``source``                    -> schema_name + ``extra['osiSource']``
    * ``description``               -> comment (datasets and fields)
    * ``datatype``                  -> data_type (``Integer`` -> ``integer``,
      ``DateTime`` -> ``timestamp``, ...); without one, ``dimension.is_time`` ->
      ``timestamp`` and anything else degrades to ``string``
    * declaration order             -> ordinal
    * ``primary_key`` / ``unique_keys`` -> primary key (non-nullable) / unique constraints
    * ``relationships[]`` (many-to-one) -> ForeignKey on the ``from`` dataset

Model-level ``metrics`` are aggregate expressions, not physical columns, so they are
ignored, as are the ontology and mapping documents and vendor extensions.

``connection_string`` is the path to an ``.osi.yaml``/``.yaml`` file (or a directory
containing one). Requires PyYAML — ``pip install relational-schema-analyzer[osi]``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..log import get_logger
from ..bitemporal import FILE
from ..bitemporal import file_mtime_iso
from ..bitemporal import to_iso as _iso
from ..types import Column, ForeignKey, Schema, SourceProvenance, Table
from .base import is_one_to_one, unique_columns

logger = get_logger(__name__)

_YAML_GLOBS = ("*.osi.yaml", "*.osi.yml", "*.yaml", "*.yml")


def _load_yaml(path: Path) -> Any:
    try:
        import yaml
    except ImportError as err:  # pragma: no cover - exercised via monkeypatch
        raise ImportError(
            "The OSI connector requires PyYAML. "
            "Install it with: pip install 'relational-schema-analyzer[osi]'"
        ) from err
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as err:
        raise RuntimeError(f"Failed to parse OSI model {path}: {err}") from err


def _resolve_model_path(connection_string: str) -> Path:
    p = Path(connection_string).expanduser()
    if p.is_dir():
        for pattern in _YAML_GLOBS:
            matches = sorted(p.glob(pattern))
            if matches:
                return matches[0]
        raise RuntimeError(f"No OSI model (*.osi.yaml / *.yaml) found under {p}")
    return p


#: Ossie logical types -> type names ``normalized_type_category`` understands.
_DATATYPES = {
    "string": "varchar",
    "integer": "integer",
    "decimal": "decimal",
    "float": "double",
    "boolean": "boolean",
    "date": "date",
    "time": "time",
    "datetime": "timestamp",
    "datetimetz": "timestamptz",
}
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_QUOTES = {'"': '"', "`": "`", "[": "]"}
#: Dialects whose expression is preferred when several are given.
_PORTABLE_DIALECTS = ("OSSIE_SQL_2026", "ANSI_SQL")


def _unquote(identifier: str) -> str | None:
    """``"Order Date"`` -> ``Order Date``; a bare identifier as is; else ``None``."""
    text = identifier.strip()
    close = _QUOTES.get(text[:1])
    if close and len(text) >= 2 and text.endswith(close):
        inner = text[1:-1]
        return inner if inner and close not in inner else None
    return text if _IDENTIFIER.match(text) else None


def _parse_source(source: Any) -> tuple[str | None, str | None]:
    """Split an OSI ``source`` ("db.schema.table") into (database, schema)."""
    if not isinstance(source, str) or not source.strip():
        return None, None
    parts = [seg for seg in source.split(".") if seg]
    database = parts[-3] if len(parts) >= 3 else None
    schema = parts[-2] if len(parts) >= 2 else None
    return database, schema


def _source_table(source: Any) -> str | None:
    """The physical table a ``source`` names, or ``None`` when it is a query."""
    if not isinstance(source, str) or not source.strip():
        return None
    parts = [seg for seg in source.strip().split(".") if seg]
    return _unquote(parts[-1]) if parts else None


def _expression_text(expression: Any) -> str | None:
    """The SQL text of a field ``expression`` in any of the layouts Ossie has used."""
    if isinstance(expression, str):
        return expression
    if not isinstance(expression, dict):
        return None
    if isinstance(expression.get("sql"), str):
        return expression["sql"]
    for key in ("nonportable_dialects", "dialects"):
        entries = [
            e
            for e in _as_list(expression.get(key))
            if isinstance(e, dict) and isinstance(e.get("expression"), str)
        ]
        if entries:
            for dialect in _PORTABLE_DIALECTS:
                for entry in entries:
                    if str(entry.get("dialect") or "").upper() == dialect:
                        return str(entry["expression"])
            return str(entries[0]["expression"])
    return None


def _models(doc: dict[str, Any]) -> list[Any]:
    """The models in a document: a ``semantic_model`` list, or the document itself."""
    if "semantic_model" in doc:
        return _as_list(doc.get("semantic_model"))
    if "datasets" in doc:
        return [doc]
    return []


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


class OsiConnector:
    """Introspect an OSI semantic model (YAML/JSON) into a :class:`Schema`."""

    def __init__(self, connection_string: str, schema_name: str = "public") -> None:
        self.connection_string = connection_string
        self.schema_name = schema_name  # informational; OSI carries its own source scope

    def get_schema(self) -> Schema:
        path = _resolve_model_path(self.connection_string)
        doc = _load_yaml(path)
        if not isinstance(doc, dict):
            raise RuntimeError("OSI model must be a mapping at the top level")

        models = _models(doc)
        version = doc.get("version")

        # Bitemporal valid time (addendum §3). OSI has no per-dataset date, so the best
        # available signal is the document's own generation stamp, falling back to the
        # file's mtime. Either way it is `file`: it dates the *model document*, not the
        # warehouse objects it describes, and those drift apart as soon as the model lags a
        # migration. OSI already degrades types honestly (§9.3.1); time is no different.
        raw_meta = doc.get("metadata")
        doc_meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        generated_at = _iso(
            doc.get("generated_at")
            or doc.get("updated_at")
            or doc_meta.get("generated_at")
        ) or file_mtime_iso(path)

        schema = Schema()
        db_hint: str | None = None
        datasets_seen = 0
        for model in models:
            if not isinstance(model, dict):
                continue
            # dataset name -> (table name, field name -> column name), per model.
            names: dict[str, tuple[str, dict[str, str]]] = {}
            for dataset in _as_list(model.get("datasets")):
                if not isinstance(dataset, dict):
                    continue
                datasets_seen += 1
                built = self._build_table(dataset)
                if built is None:
                    continue
                table, fields = built
                names[str(dataset.get("name"))] = (table.name, fields)
                database, _ = _parse_source(dataset.get("source"))
                db_hint = db_hint or database
                if generated_at:
                    table.valid_from = generated_at
                    table.valid_time_source = FILE
                if table.name in schema.tables:
                    logger.warning("OSI datasets share the physical table %s; keeping the first",
                                   table.name)
                    continue
                schema.tables[table.name] = table
            self._apply_relationships(model, schema, names)

        if not datasets_seen:
            raise RuntimeError(
                f"OSI model {path} has no datasets: expected a top-level `datasets` list "
                "(current Ossie layout) or a `semantic_model` list holding models with one"
            )
        schema.source = self._provenance(models, version, db_hint)
        return schema

    def _provenance(
        self, models: list[Any], version: Any, db_hint: str | None
    ) -> SourceProvenance:
        model_name = None
        for model in models:
            if isinstance(model, dict) and model.get("name"):
                model_name = str(model["name"])
                break
        return SourceProvenance(
            dialect="osi",
            server_version=str(version) if version is not None else None,
            database=db_hint or model_name,
            namespace=None,
        )

    def _build_table(self, dataset: dict[str, Any]) -> tuple[Table, dict[str, str]] | None:
        """The table for *dataset*, and its field-name -> column-name map."""
        name = dataset.get("name")
        if not name:
            return None
        name = str(name)
        _, schema_name = _parse_source(dataset.get("source"))
        table_name = _source_table(dataset.get("source")) or name

        columns: list[Column] = []
        fields: dict[str, str] = {}
        for ordinal, field in enumerate(_as_list(dataset.get("fields"))):
            if not isinstance(field, dict) or not field.get("name"):
                continue
            col = self._build_column(field, ordinal)
            if col.name in {c.name for c in columns}:
                logger.warning("OSI fields of %s share the column %s; keeping the first",
                               name, col.name)
                continue
            fields[str(field["name"])] = col.name
            columns.append(col)

        def physical(field_names: Any) -> list[str]:
            return [fields.get(str(f), str(f)) for f in _as_list(field_names)]

        pk = physical(dataset.get("primary_key"))
        pk_set = set(pk)
        unique_constraints: list[list[str]] = []
        seen: set[tuple[str, ...]] = set()
        for uk in _as_list(dataset.get("unique_keys")):
            cols = physical(uk)
            key = tuple(cols)
            if cols and key not in seen:
                seen.add(key)
                unique_constraints.append(cols)
        # Single-column uniqueness (PK or a 1-col unique key) marks the column unique.
        single_unique = unique_columns(pk, unique_constraints)
        for col in columns:
            col.is_primary_key = col.name in pk_set
            col.is_nullable = col.name not in pk_set
            col.is_unique = col.name in single_unique

        extra: dict[str, Any] = {}
        source = dataset.get("source")
        if isinstance(source, str) and source.strip():
            extra["osiSource"] = source.strip()
        if table_name != name:
            extra["osiName"] = name

        table = Table(
            name=table_name,
            columns=columns,
            primary_key=pk,
            schema_name=schema_name,
            comment=(dataset.get("description") or None),
            unique_constraints=unique_constraints,
            extra=extra,
        )
        return table, fields

    def _build_column(self, field: dict[str, Any], ordinal: int) -> Column:
        name = str(field["name"])
        text = _expression_text(field.get("expression"))
        column = _unquote(text) if text else None
        extra: dict[str, Any] = {}
        if column is None:
            # A computed field (or none given): keep it under the model's name, and say so.
            column = name
            if text:
                extra["osiComputed"] = True
                extra["osiExpression"] = text
        elif column != name:
            extra["osiName"] = name
        datatype = str(field.get("datatype") or "").lower()
        raw_dim = field.get("dimension")
        dimension: dict = raw_dim if isinstance(raw_dim, dict) else {}
        data_type = _DATATYPES.get(datatype) or ("timestamp" if dimension.get("is_time") else "")
        return Column(
            name=column,
            data_type=data_type,
            comment=(field.get("description") or None),
            ordinal=ordinal,
            extra=extra,
        )

    def _apply_relationships(
        self,
        model: dict[str, Any],
        schema: Schema,
        names: dict[str, tuple[str, dict[str, str]]],
    ) -> None:
        for rel in _as_list(model.get("relationships")):
            if not isinstance(rel, dict):
                continue
            from_ds = str(rel.get("from") or rel.get("from_dataset") or "")
            to_ds = str(rel.get("to") or rel.get("to_dataset") or "")
            if not (from_ds and to_ds):
                continue
            from_table, from_fields = names.get(from_ds, (from_ds, {}))
            to_table, to_fields = names.get(to_ds, (to_ds, {}))
            from_cols = [from_fields.get(str(c), str(c)) for c in _as_list(rel.get("from_columns"))]
            to_cols = [to_fields.get(str(c), str(c)) for c in _as_list(rel.get("to_columns"))]
            if not (from_cols and to_cols):
                continue
            table = schema.tables.get(from_table)
            if table is None:
                logger.debug("OSI relationship %s references unknown dataset %s",
                             rel.get("name"), from_ds)
                continue
            # OSI relationships are many-to-one (from -> to): the from columns are
            # unique only when they exactly match a unique key / PK of the from table.
            table.foreign_keys.append(
                ForeignKey(
                    columns=from_cols,
                    foreign_table=to_table,
                    foreign_columns=to_cols,
                    constraint_name=(rel.get("name") or None),
                    is_unique=is_one_to_one(from_cols, table.primary_key, table.unique_constraints),
                )
            )
