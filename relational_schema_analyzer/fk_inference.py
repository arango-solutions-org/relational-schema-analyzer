"""Foreign-key inference for schemas without declared constraints.

Snowflake does not enforce FK constraints and many Snowflake schemas
have none declared at all (PRD P6.6). Even a PostgreSQL dump or a
warehouse-landed table may have lost its referential metadata. This
module provides a *pure-Python* heuristic engine that suggests probable
FKs so the Mapping Studio / CLI can show them as "confirm to accept"
candidates without silently inventing graph topology.

Design
------

The inference engine is deliberately sampler-pluggable and
source-agnostic:

- :func:`infer_foreign_keys` takes a :class:`r2g.types.Schema` and an
  optional ``sampler`` callable. Without a sampler it returns purely
  name-driven suggestions. With a sampler, it augments every candidate
  with a value-overlap score that either boosts or vetoes it.
- The heuristic runs in two passes: single-column candidates first
  (the common ``{prefix}_id`` → ``{prefix}s.id`` case), then a
  composite pass that groups single-column candidates with the same
  local table → foreign table pair and aligns them by column order.
- Declared FKs already present on a table short-circuit the search for
  that exact column set. We never emit a suggestion that duplicates a
  declared constraint.

The engine returns :class:`InferredForeignKey` objects sorted by
``confidence`` descending. The public API is intentionally small —
callers that accept a suggestion can materialize it as a declared
:class:`~relational_schema_analyzer.types.ForeignKey` via
:meth:`InferredForeignKey.to_foreign_key`.

Heuristic details
-----------------

For every non-PK column ``c`` in every table ``T`` we consider these
patterns:

1. ``{prefix}_id`` → foreign table is singular or plural of ``prefix``
   (``user_id`` → ``user`` or ``users``). The foreign column is the
   target table's primary key if it is a single column.
2. ``{prefix}id`` (no underscore, len > 3) → same, with a penalty.
3. ``{prefix}_{pkcol}`` → for tables with a non-``id`` PK name
   (``order_sku`` → ``orders.sku``).
4. Direct PK-name match across tables for non-generic PK names
   (``sku`` in one table and ``sku`` as PK of another; we never match
   bare ``id``). A descriptive name (``url``, ``name``, ``email``, as key
   profiling defines it) is matched this way only when values will be checked
   (#27): on the BIRD benchmark's databases, ``url`` and ``name`` matched to another
   table's unique ``url`` or ``name`` were 19 of 22 wrong proposals from names alone,
   and zero overlap rejects every one of them when values are sampled.
5. A self-reference, on the name only (#46): ``reports_to``, ``parent_id`` or
   ``parent_category_id`` in ``category`` point at the table's own primary key, and
   ``manager_id`` / ``supervisor_id`` do so in a table of people (``employees``, not
   ``departments``). Base 0.7, method ``self_reference``. Value overlap cannot
   support one, because a table's own key contains nearly any small integer column's
   values.

Patterns 1–3 look for the target table by exact name first. Only when none exists
do they accept one behind a known table-name prefix (``dim_customer``,
``old_hotels``, or camelCase ``tblCustomer`` per #83), preferring the source table's own
prefix, at ``-0.1`` (#79).

Each match is filtered by JSON-level type compatibility
(``pg_type_to_json_type`` shared between PG and Snowflake). Confidence
starts at a pattern-specific base and is modulated by:

- ``+0.1`` when both columns use identical data-type strings.
- ``+0.15`` when the sampler reports overlap ≥ 0.9 (strong signal).
- ``+0.05`` when overlap ≥ 0.5.
- ``-0.25`` when overlap is 0 (hard veto unless caller disables).
- ``-0.1`` per non-nullable column that looks like it points at a
  nullable PK (usually a modelling mistake, not a real FK).

Denormalization probes — a consumer-facing API with no caller here
------------------------------------------------------------------

Alongside the value-overlap ``__call__``, every sampler exposes three probes:

- ``distinct_ratio(table, column)`` — distinct values over row count. Low means
  redundant reference data.
- ``group_single_valued(table, determinant_columns, dependent_column)`` — the
  fraction of determinant groups with a single dependent value, i.e. **functional
  dependency strength**. ``zip`` determining ``city``/``state`` is an embedded
  lookup that wants extracting into its own entity.
- ``delimiter_rate(table, column, delimiter)`` — the fraction of sampled values
  containing the delimiter. High means a multi-valued column (``"a,b,c"``) that is
  really a relationship stuffed into a string.

**Nothing in this library calls them, and that is deliberate rather than dead
code.** They are the measurement half of denormalization analysis; the engine that
interprets them — detectors, scored findings, remediation hints — lives in
``r2g``'s ``denorm.py`` and injects a sampler here. Consumers are expected to call
these directly, which is why they are documented rather than made private.

Two things a consumer should know. Each probe returns ``None`` for "could not
evaluate" and never raises, so a failed measurement degrades to *unmeasured* rather
than to a wrong number — treat ``None`` as absence of evidence, not evidence of
absence. A sample with no non-null value is "could not evaluate" too, on every engine,
not a measured 0.0 (#62). And the ``group_single_valued`` probe is the expensive one: it groups
rather than scanning, so bound it with the sampler's ``limit`` and, on a
pay-per-byte engine, a cost ceiling.

The layering here is inverted — the paradigm-neutral analysis sits in the consumer
while the library holds only the instrument — and the reasons for leaving it that
way are recorded in ``docs/DESIGN-ADDENDUM-denormalization.md``.
"""

from __future__ import annotations

import functools
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional, Sequence, TypeVar, cast

from pydantic import BaseModel, Field

from .key_profiling import _DESCRIPTIVE, _PERIOD_WORDS, _id_like, _key_form
from .log import get_logger
from .quoting import quote_ansi, quote_backtick, quote_bracket
from .redact import connection_error, redact, secrets_in
from .typemap import pg_type_to_json_type
from .types import Column, ForeignKey, Schema, Table

logger = get_logger(__name__)


# ── Public models ────────────────────────────────────────────────────


InferenceMethod = Literal[
    "name_suffix",
    "name_no_underscore",
    "pk_name_match",
    "composite",
    "self_reference",
    "role_name",
    "value_overlap",
]


class InferredForeignKey(BaseModel):
    """A single FK candidate produced by :func:`infer_foreign_keys`."""

    table: str
    columns: list[str]
    foreign_table: str
    foreign_columns: list[str]
    confidence: float = Field(ge=0.0, le=1.0)
    method: InferenceMethod
    evidence: list[str] = Field(default_factory=list)

    def to_foreign_key(self, constraint_name: Optional[str] = None) -> ForeignKey:
        """Materialize an accepted suggestion as a :class:`ForeignKey` -- labelled.

        Lets callers fold an accepted candidate back into the physical schema. It
        is saved ``enforced=False`` and, unless a name is given, named
        ``inferred:<table>_<cols>_fk`` (the overlay's naming, so each key has its
        own name). Folding it in "as if it had been declared", as this used to,
        left ``enforced`` at ``True``, which the serializer omits: the key then
        read as a constraint the source guarantees, and :mod:`.baseline` treats a
        table with an enforced FK as authoritative and skips fallback inference
        on it. The relational analogue of the Arango analyzer's edge-definition
        conversion (which stays in ``r2g``).
        """
        from .overlay import INFERRED_CONSTRAINT_PREFIX

        return ForeignKey(
            columns=list(self.columns),
            foreign_table=self.foreign_table,
            foreign_columns=list(self.foreign_columns),
            constraint_name=constraint_name
            or f"{INFERRED_CONSTRAINT_PREFIX}{self.table}_{'_'.join(self.columns)}_fk",
            enforced=False,
        )


# ── Options ─────────────────────────────────────────────────────────


@dataclass
class InferenceOptions:
    """Knobs that shape what the engine considers / returns."""

    min_confidence: float = 0.4
    generic_pk_names: frozenset[str] = field(
        default_factory=lambda: frozenset({"id", "uuid", "pk", "key"})
    )
    max_candidates_per_column: int = 3
    allow_composite: bool = True
    #: ``None`` (the default) samples whenever a sampler is passed. It used to default to
    #: ``False``, so a sampler passed on its own was silently ignored, and every caller had
    #: to write ``sample_overlap=sampler is not None`` (#60). ``False`` still turns
    #: sampling off with a sampler present; ``True`` changes nothing without one.
    sample_overlap: Optional[bool] = None
    overlap_veto_on_zero: bool = True
    #: Also look for keys whose name says nothing about the target (#80):
    #: ``customer.support_rep_id``, ``Match.home_player_1``, ``attendance.link_to_member``.
    #: Needs a sampler, and costs one sampler call per column and key it compares, up to
    #: ``max_value_probes``. Off by default: see :func:`_value_led_candidates`.
    search_by_values: bool = False
    #: The most sampler calls the value search may make in one run. A column is searched
    #: whole or not at all, so a spent budget never turns "two keys hold these values"
    #: into "one does".
    max_value_probes: int = 2000


# ── Sampler protocol ────────────────────────────────────────────────


class Overlap(float):
    """An overlap ratio that remembers whether it needed normalized comparison.

    A plain ``float`` subclass on purpose: every existing consumer — comparisons,
    arithmetic, ``float()``, r2g's re-export of :data:`SamplerResult` — keeps working
    unchanged, while :func:`_apply_sampler` can read ``normalized`` to label the
    evidence. Samplers may still return a bare ``float``; it reads as not normalized.
    """

    normalized: bool

    def __new__(cls, value: float, *, normalized: bool = False) -> "Overlap":
        self = super().__new__(cls, value)
        self.normalized = normalized
        return self

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Overlap({float(self)!r}, normalized={self.normalized!r})"


def _normalized(score: Optional[float]) -> bool:
    """Did this result come from a normalized comparison? False for bare floats."""
    return bool(getattr(score, "normalized", False))


#: Strict overlap at or above this is already conclusive, so the normalized comparison
#: is not run. 0.9 is where ``_apply_sampler``'s confidence bump saturates: a higher
#: number could not change the candidate's fate, and normalizing is not free.
#:
#: Measured on live Postgres 16, 1M-row parent, default bound, median of five runs:
#: the strict query alone is 121 ms, strict-plus-normalized is 794 ms. Normalizing
#: means a second full pass over the referenced column — which since issue #10 is read
#: whole — so it roughly doubles the expensive half. Rewriting it as a single join on
#: the normalized key only recovers ~14% (632 ms), because the cost is the
#: normalization itself, not the query shape.
#:
#: So: healthy foreign keys, the overwhelming majority, cost what they did in 0.9.1,
#: and the second pass runs only on the weak and vetoed pairs that issue #12 is about
#: — the ones where it can actually change the answer.
_STRICT_IS_CONCLUSIVE = 0.9


def _conclusive(exact: Optional[float]) -> bool:
    """Is the strict overlap good enough that normalizing cannot change the outcome?"""
    return exact is not None and exact >= _STRICT_IS_CONCLUSIVE


def _masked(sampler: Any, err: BaseException) -> str:
    """``str(err)`` with the sampler's credentials masked, for a log line (#57).

    A driver's error can repeat the password or token it was given, and these warnings go
    to whatever collects the logs. The secrets come from the sampler's own connection
    string and parameters; a plain callable sampler has neither, so its text is unchanged.
    """
    secrets = secrets_in(
        getattr(sampler, "connection_string", None), getattr(sampler, "_connect_params", None)
    )
    return redact(str(err), secrets)


def _better(exact: Optional[float], norm: Optional[float]) -> Optional[Overlap]:
    """Pick the stronger of the exact and normalized overlaps, recording which won.

    Normalization can only ever merge values, so ``norm`` is almost always ``>= exact``
    — but it also merges the *denominator*, so it is not guaranteed, and the engine
    should never be handed a worse number than the strict comparison produced.
    """
    if exact is None and norm is None:
        return None
    if exact is None:
        # Nothing to compare against, so the result cannot claim it "needed
        # normalizing" — that label exists to tell a reviewer the raw values
        # disagreed, and here the raw values were never measured.
        return Overlap(float(norm), normalized=False)  # type: ignore[arg-type]
    if norm is None:
        return Overlap(float(exact), normalized=False)
    if float(norm) > float(exact):
        return Overlap(float(norm), normalized=True)
    return Overlap(float(exact), normalized=False)


SamplerResult = Optional[float]
"""Sampler callables return an overlap ratio in [0, 1], or ``None`` to
indicate "no data / couldn't evaluate" (the engine then skips the
overlap signal rather than treating it as a veto).

Concretely this is an :class:`Overlap` — a ``float`` carrying one extra flag — but
the declared type stays ``Optional[float]`` because ``Overlap`` *is* a float and
downstream code (including r2g, which re-exports this name) must not have to change.
"""


Sampler = Callable[[str, str, str, str], SamplerResult]
"""``sampler(local_table, local_column, foreign_table, foreign_column)``

Returns the fraction of the **local** column's distinct values that are present in
the **referenced** column: ``|sampled local ∩ foreign| / |sampled local|``.

**The two sides are not symmetric, and this is the contract's load-bearing clause.**
Bounding the local side limits cost and costs only precision — a sample of the child
values is a fair estimate of the whole. Bounding the *referenced* side destroys the
measurement: a valid foreign key into a table larger than the bound is compared
against an arbitrary slice of its parent and scores far below the truth. With
``LIMIT`` and no ``ORDER BY`` that slice is the physically-first rows, so an
append-only parent whose children reference recent rows scores **zero** — and zero is
the hard veto in :func:`_apply_sampler`, which deletes the candidate outright.

So: **sample the local column; test against the whole referenced column.** Five
samplers originally bounded both sides (issue #10) because symmetry looks even-handed;
it is not.

A sampler that cannot evaluate a pair returns ``None`` ("not evaluated"), never ``0.0``
— the engine reads zero as positive evidence of *absence*, which is a different claim.

**Compare twice: strictly, and normalized.** Values that mean the same key routinely
differ in case or padding — ``CUST1`` against ``cust1``, or ``CUST1`` against the
space-padded ``CUST1   `` a ``CHAR(n)`` column becomes when landed in a warehouse.
Strict comparison scores those **zero**, which is the hard veto, so a real foreign key
is not merely unconfirmed but deleted (issue #12). Every sampler therefore measures
both the strict overlap and the overlap after ``lower(trim(...))``, returns whichever
is stronger via :func:`_better`, and the result carries ``normalized=True`` when the
relaxed comparison is what rescued it, so the evidence can say so. Labelled, not
laundered — the same rule the declared-key overlay follows.

This also makes the answer **independent of the server's collation**. MySQL and SQL
Server are commonly deployed case-insensitive, Postgres, DuckDB, Databricks and
Snowflake are not, so before this an identical schema scored differently depending on
where it lived. Normalizing explicitly means the engine decides, not the deployment.

New samplers must be registered in ``tests/test_sampler_contract.py``, which asserts
this behaviour against every sampler the module defines.
"""


# ── Entry point ─────────────────────────────────────────────────────


def infer_foreign_keys(
    schema: Schema,
    *,
    options: Optional[InferenceOptions] = None,
    sampler: Optional[Sampler] = None,
) -> list[InferredForeignKey]:
    """Return ranked FK candidates for ``schema``.

    See module docstring for the heuristic. Results are deduplicated
    (one entry per ``(table, tuple(columns), foreign_table)`` triple),
    sorted by confidence descending, and filtered by
    ``options.min_confidence``.

    A ``sampler`` adjusts confidence by value overlap (and vetoes a zero overlap)
    unless ``options.sample_overlap`` is ``False``.
    """
    opts = options or InferenceOptions()

    key_index = _build_candidate_key_index(schema)
    declared_index = _build_declared_fk_index(schema)

    checks_values = sampler is not None and opts.sample_overlap is not False
    single: list[InferredForeignKey] = []
    shared: list[InferredForeignKey] = []
    for table_name, table in schema.tables.items():
        pk_set = set(table.primary_key)
        for col in table.columns:
            # A table's lone key is usually the referenced side, never an origin. But a
            # one-to-one extension, a subtype or one slice of a combined table is keyed by
            # the very column that points at the other table (#122). Only values can say
            # which way such a link points -- `customer_details -> customers` and
            # `rental_archive -> rental` read alike -- so it is tried only when they are
            # sampled, and not for a generic name (`id`) or one naming its own table.
            lone_key = col.name in pk_set and len(table.primary_key) == 1
            if lone_key and not (
                checks_values and _lone_key_may_point_elsewhere(schema, table_name, col.name, opts)
            ):
                continue
            if _column_is_covered_by_declared_fk(col.name, table_name, declared_index):
                continue
            found = _candidates_for_column(
                schema,
                table_name,
                col,
                key_index,
                opts,
                checks_values=checks_values,
                # Values choose among the tables keyed by the same name; the usual
                # cut before sampling would keep whichever three come first.
                max_targets=_SHARED_KEY_MAX_TARGETS if lone_key else None,
            )
            if lone_key:
                shared.extend(c for c in found if c.method != "role_name")
            else:
                single.extend(found)

    # Composite pass: group single-column candidates sharing (table, foreign_table)
    composite: list[InferredForeignKey] = []
    if opts.allow_composite:
        composite = _find_composite_candidates(schema, declared_index)

    # Sampler pass: adjust confidence on every candidate we still have.
    all_candidates = single + composite + shared
    overlaps: dict[tuple[str, tuple[str, ...], str, tuple[str, ...]], float] = {}
    if sampler is not None and opts.sample_overlap is not False:
        sampled = [_apply_sampler(c, sampler, opts, overlaps) for c in all_candidates]
        all_candidates = [c for c in sampled if c is not None]
    all_candidates = _resolve_shared_keys(schema, all_candidates, overlaps)

    # Value search (#80), for columns no name rule reached. Its candidates carry their
    # overlap already, so they skip the sampler pass above.
    if checks_values and opts.search_by_values and sampler is not None:
        named = {(c.table, c.columns[0]) for c in single}
        all_candidates += _value_led_candidates(schema, named, declared_index, sampler, opts)

    # Dedup + rank + filter.
    deduped = _dedupe(all_candidates)
    ranked = sorted(deduped, key=lambda c: c.confidence, reverse=True)
    return [c for c in ranked if c.confidence >= opts.min_confidence]


# ── Internal helpers ────────────────────────────────────────────────


#: Confidence deducted when the proposed target is a UNIQUE column rather than the
#: primary key. Small on purpose: a unique column is a perfectly good referent, so
#: this only breaks ties in favour of the PK when both are plausible — it must not
#: push an otherwise-solid candidate under ``min_confidence``.
_UNIQUE_TARGET_PENALTY = 0.05

#: A reference made of the origin's own key must hold at least this share of its values
#: in the other table (#122): a key that is a reference is a subset of its target.
_SHARED_KEY_MIN_OVERLAP = 0.9
#: How many tables keyed by the same name one lone key is sampled against (#122).
_SHARED_KEY_MAX_TARGETS = 20
#: ``order_line_2``, ``payment_p2022_01``: a numbered copy or a partition, whose key is
#: its original's (the same rule key profiling uses).
_COPY_OR_PARTITION_SUFFIX = re.compile(r"(?:_[a-z]*\d+)+$", re.I)


def _period_key(col: Column) -> bool:
    """A date or time by type, or a name ending in a period word (``Year``, ``OrderYear``).

    The last word only: ``ModYearReg`` is a code that contains a year, and the province
    tables keyed by it are slices of one combined table (#122).
    """
    if col.type_category == "temporal":
        return True
    words = _key_form(col.name).split("_")
    return bool(words) and words[-1] in _PERIOD_WORDS


def _lone_key_may_point_elsewhere(
    schema: Schema, table_name: str, column: str, opts: "InferenceOptions"
) -> bool:
    """May ``table_name``'s lone key ``column`` be a reference to another table (#122)?

    Not when its name is generic (``id``), and not when it is named after its own table,
    or after the original of a numbered copy or partition (``OrderLineID`` in
    ``order_line_2``): that is the table's own identifier, the referenced side. And not
    when it is a date or a period (``Year``, ``OrderDate``): tables keyed by one are
    summaries side by side, revenue per year beside orders per year, not references.
    """
    if column.lower() in opts.generic_pk_names:
        return False
    table = schema.tables.get(table_name)
    col = _find_col(table, column) if table is not None else None
    if col is not None and _period_key(col):
        return False
    named = _tables_named_in(schema, column, table_name)
    base = _COPY_OR_PARTITION_SUFFIX.sub("", table_name)
    own = {table_name.lower(), base.lower()}
    return not any(t.lower() in own for t in named)


def _fk_id(c: "InferredForeignKey") -> tuple[str, tuple[str, ...], str, tuple[str, ...]]:
    return (c.table, tuple(c.columns), c.foreign_table, tuple(c.foreign_columns))


def _references_own_key(schema: Schema, c: "InferredForeignKey") -> bool:
    """Are ``c``'s columns exactly its origin table's primary key?"""
    local = schema.tables.get(c.table)
    return (
        local is not None
        and bool(local.primary_key)
        and {x.lower() for x in c.columns} == {x.lower() for x in local.primary_key}
    )


def _resolve_shared_keys(
    schema: Schema,
    candidates: list["InferredForeignKey"],
    overlaps: dict[tuple[str, tuple[str, ...], str, tuple[str, ...]], float],
) -> list["InferredForeignKey"]:
    """Decide which way a reference between two tables keyed alike points (#122).

    For a candidate made of its origin's own key, the values decide, when they were
    sampled: it is kept only if at least :data:`_SHARED_KEY_MIN_OVERLAP` of its values
    are found in the other table, and only if the opposite direction holds less. When
    both sides hold the same values, both directions stay, and the evidence says the
    data cannot tell them apart -- unless a third table holds them too, when none stay. A candidate whose values were not sampled is left as
    the name rules made it.
    """
    measured = {
        (frozenset(x.lower() for x in c.columns), c.table, c.foreign_table): overlaps[_fk_id(c)]
        for c in candidates
        if _fk_id(c) in overlaps
    }
    # Pairs whose two sides hold the same key values. Between two tables, both directions
    # stay and say so. When three or more tables hold the same values, every one would
    # point at every other -- n * (n - 1) links that say nothing about direction -- so
    # none of them is kept.
    mutual: dict[tuple[str, frozenset[str]], set[str]] = {}
    for c in candidates:
        avg = overlaps.get(_fk_id(c))
        if avg is None or avg < _SHARED_KEY_MIN_OVERLAP or not _references_own_key(schema, c):
            continue
        cols = frozenset(x.lower() for x in c.foreign_columns)
        reverse = measured.get((cols, c.foreign_table, c.table))
        if reverse is not None and reverse >= _SHARED_KEY_MIN_OVERLAP:
            mutual.setdefault((c.table, frozenset(x.lower() for x in c.columns)), set()).add(
                c.foreign_table
            )
    out: list[InferredForeignKey] = []
    for c in candidates:
        avg = overlaps.get(_fk_id(c))
        if avg is None or not _references_own_key(schema, c):
            out.append(c)
            continue
        if avg < _SHARED_KEY_MIN_OVERLAP:
            continue
        cols = frozenset(x.lower() for x in c.foreign_columns)
        reverse = measured.get((cols, c.foreign_table, c.table))
        if reverse is not None and reverse > avg:
            continue
        if reverse is not None and reverse >= _SHARED_KEY_MIN_OVERLAP:
            partners = mutual.get((c.table, frozenset(x.lower() for x in c.columns)), set())
            if len(partners) > 1:
                continue
            note = (
                f"'{c.table}' and '{c.foreign_table}' hold the same key values: one to one, "
                "and the data cannot say which way it points"
            )
        else:
            note = (
                f"'{c.table}' shares its key with '{c.foreign_table}', which holds its key "
                "values, so the reference points there"
            )
        out.append(c.model_copy(update={"evidence": [*c.evidence, note]}))
    return out


def _single_column_candidate_keys(table: Table) -> list[tuple[str, bool]]:
    """Single-column candidate keys of ``table`` as ``(column_name, is_primary_key)``.

    A foreign key references a *candidate key*, not specifically the primary key —
    and warehouse-landed schemas routinely carry a surrogate integer PK alongside
    the natural business key everything actually joins on::

        accounts.id          bigint  PRIMARY KEY
        accounts.account_id  text    UNIQUE      <- what children reference

    Targeting only the PK makes the real referent invisible: the sole candidate
    generated is ``child.account_id -> accounts.id``, the type check correctly
    rejects ``text -> bigint``, and the engine returns nothing on a schema it
    exists to serve.

    Uniqueness is also what supplies *direction*. Containment alone cannot: in a
    schema with three accounts, every table's ``account_id`` is contained in every
    other's, both ways. Unique on one side and non-unique on the other is what makes
    it a many-to-one rather than a coincidence.

    The PK is listed first and wins on collision, so callers ranking by position or
    by ``is_primary_key`` get the stronger referent first. Composite keys are
    excluded here; they are the composite pass's business.
    """
    keys: list[tuple[str, bool]] = []
    seen: set[str] = set()

    if len(table.primary_key) == 1:
        pk = table.primary_key[0]
        keys.append((pk, True))
        seen.add(pk.lower())

    # Declared single-column UNIQUE constraints, then the per-column flag. Both are
    # populated by the enriched connectors (DESIGN §3.1); either alone is enough.
    unique_names = [u[0] for u in table.unique_constraints if len(u) == 1]
    unique_names += [c.name for c in table.columns if c.is_unique]
    for name in unique_names:
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        keys.append((name, False))
    return keys


def _multi_column_candidate_keys(table: Table) -> list[tuple[list[str], bool]]:
    """Multi-column candidate keys of ``table`` as ``(column_names, is_primary_key)``.

    The composite counterpart of :func:`_single_column_candidate_keys`, and it exists
    for the same reason: a composite business key is just as often expressed as a
    UNIQUE constraint beside a surrogate primary key as it is as the primary key
    itself::

        accounts.id                      bigint  PRIMARY KEY
        accounts.(tenant, account_id)             UNIQUE   <- what children reference

    Scanning only ``primary_key`` made that target invisible, exactly as it did in the
    single-column case. The composite PK is listed first and wins on collision.
    """
    keys: list[tuple[list[str], bool]] = []
    seen: set[tuple[str, ...]] = set()

    if len(table.primary_key) >= 2:
        keys.append((list(table.primary_key), True))
        seen.add(tuple(c.lower() for c in table.primary_key))

    for cols in table.unique_constraints:
        if len(cols) < 2:
            continue  # single-column keys belong to the single-column pass
        sig = tuple(c.lower() for c in cols)
        if sig in seen:
            continue
        seen.add(sig)
        keys.append((list(cols), False))
    return keys


def _build_candidate_key_index(schema: Schema) -> dict[str, list[tuple[str, str, bool]]]:
    """Index tables by each single-column candidate key name.

    Returns ``{key_col_name_form: [(table_name, key_col_name, is_primary_key), ...]}``.
    Each key is indexed under both of its ``_exact_name_forms``, lower-cased and
    snake_case, so ``ProductSku`` is found as ``productsku`` and as ``product_sku``
    (#93). A key with no case boundary has one form, indexed exactly as before.
    Generic names (``id``, ``uuid``, …) do enter the index; they are consulted only
    via the ``{prefix}_id`` patterns and never matched bare (see
    :func:`_candidates_for_column`).
    """
    idx: dict[str, list[tuple[str, str, bool]]] = {}
    for table_name, table in schema.tables.items():
        for col_name, is_pk in _single_column_candidate_keys(table):
            for form in _exact_name_forms(col_name):
                idx.setdefault(form, []).append((table_name, col_name, is_pk))
    return idx


def _partition_family(table: Table) -> str:
    """The table this one's rows really belong to: its partition parent, or itself.

    A partition holds part of its parent's rows under its own name, so a reference
    between a parent and its partition — or between two siblings — is not a
    relationship. It is the same table twice.

    Only *within* a family, though. A partition's foreign keys to other tables are
    perfectly real: PostgreSQL records them on the child, which is why the connector's
    ``annotate_partition_metadata`` rolls them up to the parent. Excluding partition
    children outright therefore destroys genuine keys — measured on Pagila, it cut
    recall from 0.974 to 0.513 (#27).

    Pagila is where this surfaced: ``payment`` has seven partitions, and inference
    proposed a composite key from the parent to each child, from each child back, and
    between every pair of siblings. **56 of the 60 wrong proposals across the whole
    corpus came from that one table.**

    A table is trivially in its own family, so :func:`_make_candidate` applies this
    only between two *different* tables. A self-reference (``employees.reports_to ->
    employees.employee_id``) comes from one path only, :func:`_self_reference_candidate`,
    which accepts it on the column's name; every other path still excludes the
    column's own table.
    """
    return (table.partition_of or table.name).lower()


def _same_partition_family(schema: Schema, a: str, b: str) -> bool:
    """Are these two table names the same underlying table, via partitioning?"""
    ta, tb = schema.tables.get(a), schema.tables.get(b)
    if ta is None or tb is None:
        return False
    return _partition_family(ta) == _partition_family(tb)


def _build_declared_fk_index(schema: Schema) -> dict[str, set[tuple[str, ...]]]:
    """Index ``{table_name: {tuple(fk_columns), ...}}`` for existing FKs."""
    idx: dict[str, set[tuple[str, ...]]] = {}
    for table_name, table in schema.tables.items():
        idx[table_name] = {tuple(sorted(fk.columns)) for fk in table.foreign_keys}
    return idx


def _column_is_covered_by_declared_fk(
    col: str, table: str, declared_index: dict[str, set[tuple[str, ...]]]
) -> bool:
    fks = declared_index.get(table, set())
    return any(col in cols for cols in fks)


def _candidates_for_column(
    schema: Schema,
    table_name: str,
    col: Column,
    key_index: dict[str, list[tuple[str, str, bool]]],
    opts: InferenceOptions,
    *,
    checks_values: bool = False,
    max_targets: Optional[int] = None,
) -> list[InferredForeignKey]:
    """Produce single-column FK candidates that column ``col`` could be.

    ``checks_values`` says value overlap will be sampled afterwards, so a candidate the
    name supports only weakly can be left for the data to decide.
    """
    candidates: list[InferredForeignKey] = []
    local_lower = col.name.lower()

    # Pattern 1 / 2: {prefix}_id, {prefix}id, {prefix}_{keycol}
    #
    # #91: a camelCase or PascalCase column is read with its case boundaries as
    # underscores first — `CustomerAccountID` as `customer_account_id` — and scores as
    # that snake_case name would, as arango-schema-analyzer scores them. Lower-cased
    # alone it is `customeraccountid`, whose prefix never equals `customer_account`. The
    # lower-cased reading still runs after it, for tables named without separators
    # (`customeraccount`), but only adds targets the snake_case reading did not find, so
    # one target never takes two of the column's `max_candidates_per_column` slots. A
    # column with no case boundary has one reading, and is matched exactly as before.
    snake = _CAMEL_BOUNDARY.sub("_", col.name).lower()
    readings = [_split_prefix(snake), _split_prefix(local_lower)] if snake != local_lower else [
        _split_prefix(local_lower)
    ]
    found: set[tuple[str, str]] = set()
    for prefix_matches in readings:
        found_in_reading: set[tuple[str, str]] = set()
        for prefix, suffix, method, base_conf in prefix_matches:
            for foreign_table, foreign_col, is_pk, table_prefix in _candidate_tables_for_prefix(
                schema, prefix, table_name
            ):
                if foreign_table == table_name or (foreign_table, foreign_col) in found:
                    continue
                if suffix and suffix != foreign_col.lower():
                    # e.g. pattern `{prefix}_{keycol}` wants suffix == the key's name.
                    continue
                penalty = (0.0 if is_pk else _UNIQUE_TARGET_PENALTY) + (
                    0.0 if table_prefix is None else _PREFIXED_TABLE_PENALTY
                )
                cand = _make_candidate(
                    schema,
                    table_name,
                    [col.name],
                    foreign_table,
                    [foreign_col],
                    method=method,
                    base_confidence=base_conf - penalty,
                    evidence=[
                        f"name pattern '{col.name}' → {foreign_table}.{foreign_col}"
                        + ("" if is_pk else " (UNIQUE column, not the primary key)")
                        + (
                            ""
                            if table_prefix is None
                            else f" (matched after removing table-name prefix '{table_prefix}_')"
                        )
                    ],
                )
                if cand is not None:
                    candidates.append(cand)
                    found_in_reading.add((foreign_table, foreign_col))
        found |= found_in_reading

    # Pattern 4: the column name is itself a candidate key elsewhere (non-generic).
    # A descriptive column (`url`, `name`) shares its name with another table's unique
    # column by accident far more often than it refers to it, so from names alone it is
    # not matched (#27). Values decide when they are sampled: a real natural key such as
    # `subscriptions.email -> users.email` overlaps, an accidental one does not.
    descriptive = bool(_DESCRIPTIVE.search(col.name)) and not _id_like(col.name)
    if local_lower not in opts.generic_pk_names and (checks_values or not descriptive):
        # #93: also by the column's snake_case form, so `ProductSku` finds a
        # `product_sku` key. The lower-cased lookup comes first and is unchanged, so no
        # existing match moves; the second only adds keys the first did not find.
        key_matches = list(key_index.get(local_lower, []))
        if snake != local_lower:
            key_matches += [m for m in key_index.get(snake, []) if m not in key_matches]
        for foreign_table, foreign_col, is_pk in _within_own_copy(table_name, key_matches):
            if foreign_table == table_name:
                continue
            if foreign_col.lower() != local_lower and (foreign_table, foreign_col) in found:
                # Found only through a #93 snake_case form, and the name patterns
                # already proposed it: a repeat here would take one of the column's
                # slots and could push out a different suggestion (PR #94 review:
                # `user_id` lost `user_profile.user_id` to a second `Users.UserId`).
                # Matches on the same lower-cased name are left exactly as before.
                continue
            cand = _make_candidate(
                schema,
                table_name,
                [col.name],
                foreign_table,
                [foreign_col],
                method="pk_name_match",
                base_confidence=0.55 - (0.0 if is_pk else _UNIQUE_TARGET_PENALTY),
                evidence=[
                    f"column '{col.name}' matches the "
                    f"{'primary key' if is_pk else 'UNIQUE column'} of "
                    f"'{foreign_table}' (non-generic name)"
                ],
            )
            if cand is not None:
                candidates.append(cand)

    # A row pointing at another row of its own table (#46): only on the column's name.
    self_ref = _self_reference_candidate(schema, table_name, col)
    if self_ref is not None:
        candidates.append(self_ref)

    # A key named for its role (#80), tried only when nothing above matched, so no
    # existing proposal moves.
    if not candidates:
        candidates = _role_named_candidates(schema, table_name, col, key_index)

    # One slot per target table (#95), then trim to top-N per column. A target found by
    # a name pattern and again by key name (`orders.customer_id` -> `customers`) appeared
    # twice here, and the repeat could take the last slot from a different suggestion;
    # `_dedupe` merged it away only after the cut, so nothing replaced it. Merging first,
    # by the same rule `_dedupe` uses (the higher confidence wins, the earlier on a tie),
    # changes no score: the repeat's confidence is the one `_dedupe` would have kept.
    best: dict[str, InferredForeignKey] = {}
    for cand in candidates:
        prior = best.get(cand.foreign_table)
        if prior is None or cand.confidence > prior.confidence:
            best[cand.foreign_table] = cand
    candidates = sorted(best.values(), key=lambda c: c.confidence, reverse=True)
    return candidates[: max_targets or opts.max_candidates_per_column]


#: A trailing ordinal: ``home_player_1``, ``atom_id2``. Several columns playing the same
#: role in one row, numbered.
_ORDINAL = re.compile(r"_?\d+$")
#: Base confidence of a key found after removing role words (#80): the pattern 1 base
#: (0.75) less the 0.15 a name that needed reading between the lines costs. With
#: identical types it lands at 0.7, under every exact name match.
_ROLE_NAME_BASE = 0.6
#: The same for a name ending in another table's key name, from the pattern 4 base.
_ROLE_KEY_NAME_BASE = 0.55


def _role_named_candidates(
    schema: Schema,
    table_name: str,
    col: Column,
    key_index: dict[str, list[tuple[str, str, bool]]],
) -> list[InferredForeignKey]:
    """A key named for the role it plays before the thing it points at (#80).

    ``film.original_language_id`` points at ``language``, ``posts.OwnerUserId`` at
    ``users``, ``superhero.eye_colour_id`` at ``colour``, and ``Match.home_team_api_id``
    at ``Team.team_api_id``. Patterns 1–4 read the whole name before ``_id`` as the
    table, so they found none of these.

    Two readings, the first that finds anything wins:

    1. ``{role}_{table}_id``: drop leading words one at a time, the fewest first, until
       what is left before ``_id`` names a table (exactly, or behind a known table-name
       prefix, as pattern 1 finds it).
    2. ``{role}_{key}``: the name ends with another table's non-generic key name. Not a
       descriptive key (``player_name`` is not ``League.name``; see #27).

    A trailing ordinal is a role too (``atom_id2``), so it is removed first and then the
    whole name may be read. Base 0.6 and 0.55, below every exact match.

    Measured on Chinook, Northwind, Pagila and the BIRD benchmark's 11 dev databases:
    12 keys found, none of them wrong.
    """
    snake = _CAMEL_BOUNDARY.sub("_", col.name).lower()
    stripped = _ORDINAL.sub("", snake)
    ordinal = snake[len(stripped):].lstrip("_")
    words = [w for w in stripped.split("_") if w]
    first = 0 if ordinal else 1  # with no ordinal, at least one role word must go
    out: list[InferredForeignKey] = []

    def removed(i: int) -> str:
        parts = ([f"role word(s) '{'_'.join(words[:i])}_'"] if i else []) + (
            [f"ordinal '{ordinal}'"] if ordinal else []
        )
        return " and ".join(parts)

    if len(words) >= 2 and words[-1] == "id":
        for i in range(first, len(words) - 1):
            hits = [
                h
                for h in _candidate_tables_for_prefix(schema, "_".join(words[i:-1]), table_name)
                if h[0] != table_name
            ]
            for foreign_table, foreign_col, is_pk, table_prefix in hits:
                penalty = (0.0 if is_pk else _UNIQUE_TARGET_PENALTY) + (
                    0.0 if table_prefix is None else _PREFIXED_TABLE_PENALTY
                )
                cand = _make_candidate(
                    schema,
                    table_name,
                    [col.name],
                    foreign_table,
                    [foreign_col],
                    method="role_name",
                    base_confidence=_ROLE_NAME_BASE - penalty,
                    evidence=[
                        f"name '{col.name}' → {foreign_table}.{foreign_col} "
                        f"after removing {removed(i)}"
                    ],
                )
                if cand is not None:
                    out.append(cand)
            if hits:
                return out

    for i in range(first, len(words)):
        tail = "_".join(words[i:])
        if tail in ("id", "uuid", "pk", "key") or _DESCRIPTIVE.search(tail):
            continue
        for foreign_table, foreign_col, is_pk in _within_own_copy(
            table_name, key_index.get(tail, [])
        ):
            if foreign_table == table_name:
                continue
            cand = _make_candidate(
                schema,
                table_name,
                [col.name],
                foreign_table,
                [foreign_col],
                method="role_name",
                base_confidence=_ROLE_KEY_NAME_BASE
                - (0.0 if is_pk else _UNIQUE_TARGET_PENALTY),
                evidence=[
                    f"name '{col.name}' ends with the "
                    f"{'primary key' if is_pk else 'UNIQUE column'} '{foreign_col}' of "
                    f"'{foreign_table}' after removing {removed(i)}"
                ],
            )
            if cand is not None:
                out.append(cand)
        if out:
            return out
    return out


#: A value search keeps a key only if it holds at least this share of the column's
#: sampled values: NVIDIA Auto Ontology's threshold for the same search.
_VALUE_SEARCH_MIN_OVERLAP = 0.9
#: Base confidence of a key found by values alone: under every name match, above
#: ``min_confidence``. The overlap is already measured, so nothing is added for it.
_VALUE_OVERLAP_BASE = 0.5
#: Words naming a label, not a reference (NVIDIA's skip list, beside key profiling's
#: descriptive words).
_LABEL_WORDS = re.compile(r"(label|desc|comment|note)", re.I)
#: Words naming a measure. A count or an amount is a small number that a large, dense
#: key happens to contain: ``posts.ViewCount`` sat inside ``postHistory.Id`` (#80).
_MEASURE_WORDS = re.compile(
    r"(count|amount|qty|quantity|price|total|sum|score|size|length|age|rank|weight"
    r"|height|balance|cost|rate|percent|pct)",
    re.I,
)
_VALUE_SEARCH_CATEGORIES = frozenset({"integer", "decimal", "string", "uuid"})
_FLOATING = re.compile(r"^\s*(float|double|real|binary_double|binary_float)", re.I)


def _tables_named_in(schema: Schema, name: str, source_table: str) -> set[str]:
    """Every table some run of the column name's words names, as pattern 1 finds one."""
    words = [w for w in _ORDINAL.sub("", _CAMEL_BOUNDARY.sub("_", name).lower()).split("_") if w]
    words = [w for w in words if w not in _KEY_WORDS]
    found: set[str] = set()
    for i in range(len(words)):
        for j in range(i + 1, len(words) + 1):
            found |= {
                h[0] for h in _candidate_tables_for_prefix(schema, "_".join(words[i:j]), source_table)
            }
    return found


def _value_search_skips(schema: Schema, table_name: str, col: Column) -> bool:
    """Is this column one the value search should leave alone? See the guards below."""
    if col.type_category not in _VALUE_SEARCH_CATEGORIES or _FLOATING.match(col.data_type):
        return True
    name = col.name
    if (_DESCRIPTIVE.search(name) and not _id_like(name)) or _LABEL_WORDS.search(name):
        return True
    if _MEASURE_WORDS.search(name) and not _id_like(name):
        return True
    # Named for its own table, it is that table's own identifier, not a reference:
    # `Team.team_fifa_api_id` sat inside `Player_Attributes.id` by coincidence.
    return name.lower() not in ("id",) and table_name in _tables_named_in(schema, name, table_name)


def _value_led_candidates(
    schema: Schema,
    named: set[tuple[str, str]],
    declared_index: dict[str, set[tuple[str, ...]]],
    sampler: Sampler,
    opts: InferenceOptions,
) -> list[InferredForeignKey]:
    """Keys the name says nothing about, found by which key holds the values (#80).

    Every other way of finding a candidate starts from the column's name, so values
    could confirm a key but never find one: ``customer.support_rep_id → employee``,
    ``Match.home_player_1 → Player.player_api_id`` and ``attendance.link_to_member →
    member.member_id`` were never proposed.

    This compares a column that no name rule reached with every declared single-column
    key of a compatible type in another table, and proposes one only when **exactly
    one** key holds at least 90% of its sampled values. Short integers sit in nearly
    every sequential key, so they come out ambiguous and nothing is proposed; that is
    the main protection, and it means ``ship_via`` (values 1-3) is still not found.
    The others:

    * not a view, not the table's own one-column primary key, not a column a declared
      key already covers, not a type with no business being a key (floating point,
      dates, booleans);
    * not a descriptive, label or measure name (``url``, ``label``, ``ViewCount``);
    * not a column named for its own table (``Team.team_fifa_api_id``);
    * not a target the name contradicts: ``home_player_1`` may point only at a table
      called player, and a name naming no table may point anywhere;
    * within the source table's own copy (``old_``/``new_``), as for names (#81).

    Measured on Chinook, Northwind, Pagila and the BIRD benchmark's 11 dev databases:
    38 keys found, none wrong, in 2,275 sampler calls. The guards were written against
    the four wrong proposals that corpus showed without them, so the corpus cannot be
    their test as well, which is why the search is off by default.
    """
    out: list[InferredForeignKey] = []
    budget = opts.max_value_probes
    skipped_for_budget = 0
    for table_name, table in schema.tables.items():
        if table.is_view:
            continue
        own_pk = table.primary_key[0] if len(table.primary_key) == 1 else None
        for col in table.columns:
            if (
                (table_name, col.name) in named
                or col.name == own_pk
                or _column_is_covered_by_declared_fk(col.name, table_name, declared_index)
                or _value_search_skips(schema, table_name, col)
            ):
                continue
            targets = _value_search_targets(schema, table_name, col)
            if not targets:
                continue
            if len(targets) > budget:
                skipped_for_budget += 1
                continue
            hits: list[tuple[str, str, bool, float]] = []
            for foreign_table, foreign_col, is_pk in targets:
                budget -= 1
                try:
                    overlap = sampler(table_name, col.name, foreign_table, foreign_col)
                except Exception as err:  # noqa: BLE001
                    logger.warning(
                        "fk_value_search_failed",
                        table=table_name,
                        column=col.name,
                        foreign_table=foreign_table,
                        error=_masked(sampler, err),
                    )
                    hits = []  # a key we could not check might also hold the values
                    break
                if overlap is None:
                    hits = []  # not evaluated: as above, it might hold them too
                    break
                if overlap >= _VALUE_SEARCH_MIN_OVERLAP:
                    hits.append((foreign_table, foreign_col, is_pk, overlap))
                    if len(hits) > 1:
                        break  # ambiguous: the rest cannot make it one
            if len(hits) != 1:
                continue
            foreign_table, foreign_col, is_pk, overlap = hits[0]
            named_tables = _tables_named_in(schema, col.name, table_name) - {table_name}
            if named_tables and foreign_table not in named_tables:
                continue  # the name says it points somewhere else
            note = " (after normalizing case/whitespace)" if _normalized(overlap) else ""
            out.append(
                InferredForeignKey(
                    table=table_name,
                    columns=[col.name],
                    foreign_table=foreign_table,
                    foreign_columns=[foreign_col],
                    confidence=_VALUE_OVERLAP_BASE,
                    method="value_overlap",
                    evidence=[
                        f"found by values, not by name: {float(overlap):.2f} of sampled "
                        f"values are in {foreign_table}.{foreign_col}"
                        f"{'' if is_pk else ' (UNIQUE column)'}{note}, and in no other "
                        f"key of a compatible type"
                    ],
                )
            )
    if skipped_for_budget:
        logger.warning(
            "fk_value_search_budget_spent",
            columns_not_searched=skipped_for_budget,
            max_value_probes=opts.max_value_probes,
        )
    return out


def _value_search_targets(
    schema: Schema, table_name: str, col: Column
) -> list[tuple[str, str, bool]]:
    """The declared single-column keys a value search compares ``col`` with.

    Never a date or time key (#127). The search already leaves local dates alone
    (:data:`_VALUE_SEARCH_CATEGORIES`), and :func:`_types_compatible` counts dates as
    text, so without this every text column searched -- a city, a phone number -- was
    measured against any table keyed by a date, failing on the cast or answering "no"
    while spending the probe budget.
    """
    targets: list[tuple[str, str, bool]] = []
    for foreign_table, foreign in schema.tables.items():
        if foreign_table == table_name or _same_partition_family(schema, table_name, foreign_table):
            continue
        for key_col, is_pk in _single_column_candidate_keys(foreign):
            fcol = _find_col(foreign, key_col)
            if (
                fcol is not None
                and fcol.type_category != "temporal"
                and _types_compatible(col, fcol)
            ):
                targets.append((foreign_table, key_col, is_pk))
    return _within_own_copy(table_name, targets)


#: Words that say a column points at another row of its own table, in any table:
#: ``category.parent_id``, ``employee.reports_to``.
_SELF_ROLE_WORDS = frozenset({"parent"})
#: Words that say so only in a table of people. ``employees.manager_id`` names another
#: employee, but ``departments.manager_id`` names an employee too, not a department.
_PERSON_ROLE_WORDS = frozenset({"manager", "supervisor", "superior"})
#: Singular names of tables that hold people, for :data:`_PERSON_ROLE_WORDS`.
_PERSON_TABLES = frozenset(
    {"employee", "staff", "user", "person", "people", "member", "worker", "agent", "personnel"}
)
#: Suffixes that name the key, not the thing: ``parent_id``, ``manager_key``.
_KEY_WORDS = frozenset({"id", "key", "no", "num", "code", "ref"})
#: Base confidence of a self-reference. It rests on the name alone: value overlap
#: cannot support it, because a table's own sequential key contains nearly any small
#: integer column's values (#46, as NVIDIA Auto Ontology found).
_SELF_REFERENCE_BASE = 0.7


def _self_reference_candidate(
    schema: Schema, table_name: str, col: Column
) -> Optional[InferredForeignKey]:
    """``col`` pointing at its own table's primary key, if its name says so (#46).

    The name has to carry it, because nothing else can: ``reports_to``, ``parent_id``,
    ``parent_category_id`` in ``category``, or ``manager_id`` in a table of people. What
    is left after the role word and a key suffix must be empty or the table's own name,
    so ``parent_company_id`` in ``employee`` is not one (it names another table, for
    the ordinary patterns), and neither is ``manager_name`` (a description).

    The target is the table's single-column primary key, never the column itself.
    """
    table = schema.tables.get(table_name)
    if table is None or len(table.primary_key) != 1 or table.primary_key[0] == col.name:
        return None
    tokens = [t for t in _CAMEL_BOUNDARY.sub("_", col.name).lower().split("_") if t]
    if tokens[:2] == ["reports", "to"] or tokens[:1] == ["reportsto"]:
        role, rest = "reports_to", tokens[2 if tokens[0] == "reports" else 1 :]
    else:
        roles = [t for t in tokens if t in _SELF_ROLE_WORDS | _PERSON_ROLE_WORDS]
        if len(roles) != 1:
            return None
        role = roles[0]
        rest = [t for t in tokens if t != role]
    rest = [t for t in rest if t not in _KEY_WORDS]

    split = _table_name_prefix(table_name)
    own_names = set(_exact_name_forms(table_name)) | ({split[1]} if split else set())
    own_singular = {_singularize(n) for n in own_names} | own_names
    if rest:
        joined = "_".join(rest)
        if own_names.isdisjoint({joined, _pluralize(joined), _singularize(joined)}):
            return None
    if role in _PERSON_ROLE_WORDS and own_singular.isdisjoint(_PERSON_TABLES):
        return None

    target = table.primary_key[0]
    return _make_candidate(
        schema,
        table_name,
        [col.name],
        table_name,
        [target],
        method="self_reference",
        base_confidence=_SELF_REFERENCE_BASE,
        evidence=[
            f"name '{col.name}' says it refers to another row of '{table_name}' ({role})"
        ],
    )


def _split_prefix(col_lower: str) -> list[tuple[str, str, InferenceMethod, float]]:
    """Return ``(prefix, required_suffix, method, base_confidence)`` tuples
    a column name could resolve to.

    The ``required_suffix`` is used by pattern 3 to insist on a specific
    PK column name; otherwise it is ``""`` which accepts any single-col
    PK.
    """
    out: list[tuple[str, str, InferenceMethod, float]] = []
    # Pattern 1: ends with _id
    if col_lower.endswith("_id") and len(col_lower) > 3:
        out.append((col_lower[:-3], "", "name_suffix", 0.75))
    # Pattern 3: {prefix}_{suffix} where suffix looks like a PK name
    if "_" in col_lower:
        prefix, _, suffix = col_lower.rpartition("_")
        if prefix and suffix and suffix not in ("", "id") and len(suffix) >= 2:
            out.append((prefix, suffix, "name_suffix", 0.6))
    # Pattern 2: ends with 'id' but no underscore (userid, orderid)
    if (
        col_lower.endswith("id")
        and not col_lower.endswith("_id")
        and len(col_lower) > 3
        and col_lower != "uuid"
    ):
        out.append((col_lower[:-2], "", "name_no_underscore", 0.45))
    return out


#: Table-name prefixes that mark a table's role or copy rather than what it holds
#: (#79). Warehouses name the customer table ``dim_customer``, staging layers
#: ``stg_customer``, and a migration often keeps ``old_hotels`` beside ``new_hotels``.
#: Matched as the whole first ``_``-separated word, case-insensitively.
#:
#: A fixed list on purpose. Treating *any* first word as a prefix would read
#: ``order_items`` as an ``order_`` copy of ``items``, and ``order_items.product_id``
#: would then go looking for an ``order_products`` table.
_TABLE_NAME_PREFIXES = frozenset(
    {"dim", "fact", "fct", "stg", "tbl", "raw", "src", "ref", "lkp", "old", "new", "legacy"}
)
#: Numbered copies — ``v1_``, ``v2_`` — are the same kind of prefix as ``old_``/``new_``.
_VERSION_PREFIX = re.compile(r"v\d+")
#: Prefixes of tables that exist to be referenced. When ``dim_customer`` and
#: ``stg_customer`` both match, a fact table means the dimension: dbt puts staging and
#: mart models in one schema by default, and without this every fact-table key gets a
#: second, wrong proposal into the staging copy (PR #82 review).
_REFERENCE_TABLE_PREFIXES = frozenset({"dim", "ref", "lkp"})

#: Confidence deducted when the target was found only after removing a table-name
#: prefix. The same size as the nullable-key adjustment: enough that an exact name
#: wins any tie, not enough to push a candidate under ``min_confidence`` by itself.
_PREFIXED_TABLE_PENALTY = 0.1


@functools.lru_cache(maxsize=65536)
def _table_name_prefix(table_name: str) -> Optional[tuple[str, str]]:
    """Split ``dim_customer`` or ``tblCustomer`` into ``(prefix, rest)``, both lower-cased.

    ``None`` without a known prefix.

    Cached: the target lookup asks this for every table on every column's name pattern,
    so on 600 tables × 20 columns the uncached camelCase fallback made inference 5–7×
    slower than before it (PR #89 review). The answer depends on the name alone, and
    the bound keeps a long-running process (the MCP server) from growing it forever.
    """
    head, sep, rest = table_name.lower().partition("_")
    if sep and rest and (head in _TABLE_NAME_PREFIXES or _VERSION_PREFIX.fullmatch(head)):
        return head, rest
    return _camel_case_prefix(table_name)


#: A numbered copy's prefix at the start of a camelCase name: ``v2`` in ``v2Rooms``.
_VERSION_HEAD = re.compile(r"[vV]\d+")


def _camel_case_prefix(table_name: str) -> Optional[tuple[str, str]]:
    """A known prefix run into a camelCase or PascalCase name (#83).

    Legacy SQL Server and Access schemas write ``tblCustomer`` rather than
    ``tbl_customer``; ``dimCustomer``, ``DimCustomer`` and ``V2Rooms`` split the same way.
    The name must go on with a capital, so ``dimension``, ``newsItems`` and ``Newcomers``
    stay whole. A word prefix must also hold a lower-case letter, because an all-capitals
    name has no case boundary at all: ``NEWSLETTERS`` is not ``NEW`` + ``SLETTERS``, and
    ``OLDHotels`` stays whole too. A version prefix needs no such letter, since its digit
    already ends it. Candidates are tried longest first: no prefix in today's list starts
    another, so at most one can match, but the order stays fixed (the list is a set) if
    such a prefix is ever added.

    The same rule as arango-schema-analyzer's ``_camel_prefix`` (its PRs #83 and #85),
    so the two engines read these names the same way. One difference: the rest comes back
    in snake_case (``CustomerAccount`` → ``customer_account``), because RSA compares it
    with names derived from snake_case columns, underscores included; ASA strips
    separators before comparing, so it never needed this.
    """
    lowered = table_name.lower()
    heads = [p for p in _TABLE_NAME_PREFIXES if lowered.startswith(p)]
    version = _VERSION_HEAD.match(table_name)
    if version:
        heads.append(version.group(0))
    for head in sorted(heads, key=len, reverse=True):
        n = len(head)
        rest = table_name[n:]
        is_version = _VERSION_HEAD.fullmatch(table_name[:n]) is not None
        if rest[:1].isupper() and (is_version or any(ch.islower() for ch in table_name[:n])):
            return table_name[:n].lower(), _CAMEL_BOUNDARY.sub("_", rest).lower()
    return None


#: A lower-case letter or digit followed by a capital: where camelCase would put ``_``.
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


@functools.lru_cache(maxsize=65536)
def _exact_name_forms(table_name: str) -> frozenset[str]:
    """The forms a table's whole name is matched in: lower-cased, and snake_case (#88).

    ``CustomerAccount`` is compared as ``customeraccount`` and as ``customer_account``,
    so ``customer_account_id`` finds it. Before #88 only the lower-cased form was tried,
    and a multi-word PascalCase table never matched a snake_case column. A name with no
    case boundary (``customers``, ``CUSTOMERS``) has one form, unchanged.

    Cached for the same reason as ``_table_name_prefix``: it is asked for every table on
    every column's name pattern.
    """
    return frozenset({table_name.lower(), _CAMEL_BOUNDARY.sub("_", table_name).lower()})


# ── Copies of one schema (#81) ──────────────────────────────────────

#: Prefixes that mark a *copy* of the same tables: a migration's ``old_``/``new_``,
#: ``legacy_``, numbered ``v1_``/``v2_`` (see ``_VERSION_PREFIX``), and the pipeline layers
#: ``stg_``/``raw_``/``src_``, each a copy of the data before it. Listed explicitly, so a
#: prefix added to ``_TABLE_NAME_PREFIXES`` later is *not* a copy until someone says so:
#: treating tables as copies removes suggestions, so the safe default is not to.
_COPY_PREFIXES = frozenset({"old", "new", "legacy", "stg", "raw", "src"})
#: Prefixes that mark a role, not a copy: a ``dim_`` and a ``fact_`` table are different
#: tables by design, and ``tbl_`` marks nothing at all. Every prefix in
#: ``_TABLE_NAME_PREFIXES`` is in exactly one of the two sets (a test checks it).
_ROLE_PREFIXES = frozenset({"dim", "fact", "fct", "ref", "lkp", "tbl"})


def _copy_of(table_name: str) -> Optional[str]:
    """The copy ``table_name`` belongs to (``"old"`` for ``old_rental``), or ``None``."""
    split = _table_name_prefix(table_name)
    if split is None:
        return None
    prefix = split[0]
    return prefix if prefix in _COPY_PREFIXES or _VERSION_PREFIX.fullmatch(prefix) else None


def _within_own_copy(
    source_table: str, matches: list[tuple[str, str, bool]]
) -> list[tuple[str, str, bool]]:
    """Key-name matches, without other copies' tables when the source's copy has one (#81).

    ``old_payment.rental_id`` matches the key of ``old_rental`` and of ``new_rental``
    equally; the name gives no reason to cross into the other copy, so only ``old_rental``
    stays. A match only another copy has is kept: ``new_hotel_xref.old_hotel_code``, a key
    that only ``old_hotels`` holds, is a migration mapping saying which copy it means. A
    table outside every copy is never dropped.
    """
    own = _copy_of(source_table)
    if own is None or not any(_copy_of(t) == own for t, _, _ in matches):
        return matches
    return [m for m in matches if _copy_of(m[0]) in (own, None)]


def _candidate_tables_for_prefix(
    schema: Schema, prefix: str, source_table: str
) -> list[tuple[str, str, bool, Optional[str]]]:
    """Return ``(table_name, key_column, is_primary_key, table_name_prefix)`` for every
    single-column candidate key of the tables whose name matches ``prefix`` in
    singular/plural form.

    One table can contribute several entries — a surrogate PK *and* a natural unique
    key are both legitimate referents, and which one a given child column actually
    points at is decided downstream by the type check and the confidence ranking.

    The name is tried in three steps, and the first that finds a table wins (#79):

    1. **Exactly** — ``customer_id`` → ``customer`` / ``customers``, and
       ``customer_account_id`` → ``CustomerAccount`` (#88, ``_exact_name_forms``). A
       lower-case or all-capitals name matches as it always did. The one answer that can
       change: a column that used to fall through to a prefixed table only because a
       multi-word PascalCase table was invisible now finds that table, as an exact name
       should.
    2. **With the source table's own prefix** — ``old_rooms.hotel_id`` →
       ``old_hotels``, never ``new_hotels``. A copy of a schema refers within itself.
    3. **With any known prefix** — ``fact_sales.customer_id`` → ``dim_customer``. A
       reference-table prefix (``dim_``, ``ref_``, ``lkp_``) wins over the rest, so
       ``stg_customer`` beside ``dim_customer`` is not proposed. Otherwise, if several
       copies match (``old_hotels`` and ``new_hotels`` from an unprefixed
       ``bookings``), all are returned: nothing in the names says which is meant.

    ``table_name_prefix`` is ``None`` for an exact match and the removed prefix
    otherwise, so the caller can lower the score and say why.
    """
    if not prefix:
        return []
    target_names = {prefix, _pluralize(prefix), _singularize(prefix)}

    exact: list[str] = []
    prefixed: list[tuple[str, str]] = []  # (table_name, its prefix)
    for table_name in schema.tables:
        if not _exact_name_forms(table_name).isdisjoint(target_names):
            exact.append(table_name)
            continue
        split = _table_name_prefix(table_name)
        if split is not None and split[1] in target_names:
            prefixed.append((table_name, split[0]))

    chosen: list[tuple[str, Optional[str]]]
    if exact:
        chosen = [(t, None) for t in exact]
    else:
        source_split = _table_name_prefix(source_table)
        same_copy = [
            (t, p) for t, p in prefixed if source_split is not None and p == source_split[0]
        ]
        reference = [(t, p) for t, p in prefixed if p in _REFERENCE_TABLE_PREFIXES]
        chosen = list(same_copy or reference or prefixed)

    return [
        (table_name, col_name, is_pk, table_prefix)
        for table_name, table_prefix in chosen
        for col_name, is_pk in _single_column_candidate_keys(schema.tables[table_name])
    ]


from .naming import pluralize as _pluralize  # noqa: E402
from .naming import singularize as _singularize  # noqa: E402


def _make_candidate(
    schema: Schema,
    table: str,
    columns: list[str],
    foreign_table: str,
    foreign_columns: list[str],
    *,
    method: InferenceMethod,
    base_confidence: float,
    evidence: list[str],
) -> Optional[InferredForeignKey]:
    """Validate type compatibility and assemble an :class:`InferredForeignKey`.

    Returns ``None`` if the types are incompatible (we never suggest an
    FK from a ``boolean`` column to an ``integer`` PK, for example).
    """
    local_tbl = schema.tables.get(table)
    foreign_tbl = schema.tables.get(foreign_table)
    if local_tbl is None or foreign_tbl is None:
        return None
    if table != foreign_table and _same_partition_family(schema, table, foreign_table):
        return None  # the same table twice; see _partition_family

    confidence = base_confidence
    details = list(evidence)

    for lcol_name, fcol_name in zip(columns, foreign_columns):
        lcol = _find_col(local_tbl, lcol_name)
        fcol = _find_col(foreign_tbl, fcol_name)
        if lcol is None or fcol is None:
            return None
        if not _types_compatible(lcol, fcol):
            return None
        if lcol.data_type.strip().lower() == fcol.data_type.strip().lower():
            confidence += 0.1
            details.append(f"identical data_type '{lcol.data_type}'")
        if (not lcol.is_nullable) and fcol.is_nullable:
            # Unusual: a non-nullable child pointing at a nullable-PK parent.
            confidence -= 0.1
            details.append(
                f"'{table}.{lcol_name}' is NOT NULL but '{foreign_table}.{fcol_name}' is nullable"
            )

    confidence = max(0.0, min(1.0, confidence))
    return InferredForeignKey(
        table=table,
        columns=list(columns),
        foreign_table=foreign_table,
        foreign_columns=list(foreign_columns),
        confidence=round(confidence, 3),
        method=method,
        evidence=details,
    )


def _find_col(table: Table, name: str) -> Optional[Column]:
    for c in table.columns:
        if c.name == name:
            return c
    return None


_COMPATIBLE_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"integer", "float"}),  # numeric join is common across NUMBER/int
    frozenset({"string"}),
    frozenset({"boolean"}),
)


def _types_compatible(a: Column, b: Column) -> bool:
    aj = pg_type_to_json_type(a.data_type)
    bj = pg_type_to_json_type(b.data_type)
    if aj == bj:
        return True
    for group in _COMPATIBLE_GROUPS:
        if aj in group and bj in group:
            return True
    return False


def _find_composite_candidates(
    schema: Schema,
    declared_index: dict[str, set[tuple[str, ...]]],
) -> list[InferredForeignKey]:
    """Directly scan the schema for composite FK candidates.

    For every multi-column *candidate key* ``(k1, …, kn)`` of every foreign table
    ``F`` — its composite primary key, and each composite UNIQUE constraint — find
    local tables ``L`` that contain every ``ki`` with a type compatible with
    ``F.ki``. Emit a composite suggestion preserving the key's column order.

    Considering UNIQUE constraints and not just the PK is the composite half of the
    same fix applied to single columns: a composite business key is as often a
    UNIQUE beside a surrogate ``id`` as it is the primary key. A UNIQUE target is
    ranked just below an otherwise-identical PK target.

    This is intentionally independent of the single-column pass: the
    child column names don't have to match the parent table's name
    (a common modelling style for junction tables whose name is
    unrelated to its parents, e.g. ``enrollments`` referencing
    ``course_offerings``).
    """
    out: list[InferredForeignKey] = []

    targets = [
        (name, tbl, key_names, is_pk)
        for name, tbl in schema.tables.items()
        for key_names, is_pk in _multi_column_candidate_keys(tbl)
    ]
    # #81: which multi-column keys each copy holds, to tell a twin from a real reference.
    keys_by_copy: dict[str, set[frozenset[str]]] = {}
    for name, _, key_names, _ in targets:
        copy = _copy_of(name)
        if copy is not None:
            keys_by_copy.setdefault(copy, set()).add(frozenset(k.lower() for k in key_names))

    for foreign_table, foreign, key_names, is_pk in targets:
        maybe_pk_cols = [_find_col(foreign, k) for k in key_names]
        if any(pc is None for pc in maybe_pk_cols):
            continue
        pk_cols = cast("list[Column]", maybe_pk_cols)
        foreign_copy = _copy_of(foreign_table)
        key_signature = frozenset(k.lower() for k in key_names)

        for local_table, local in schema.tables.items():
            if local_table == foreign_table:
                continue
            if _same_partition_family(schema, local_table, foreign_table):
                continue  # a parent and its partition are the same table
            local_copy = _copy_of(local_table)
            if (
                local_copy is not None
                and foreign_copy is not None
                and local_copy != foreign_copy
                and key_signature in keys_by_copy.get(local_copy, set())
            ):
                # #81: the local table's own copy holds this same key — often the local
                # table itself, as `new_film_actor` does against `old_film_actor` — so
                # reaching into the other copy is matching a table against its twin.
                continue
            local_pk_set = set(local.primary_key)
            # Require every PK column name to be present in the local
            # table as a non-PK-only column (it may still participate
            # in the local PK — that's fine, e.g. a junction table
            # whose own PK is the composite FK).
            matched: list[Column] = []
            ok = True
            for pc in pk_cols:
                lcol = _find_col(local, pc.name)
                if lcol is None:
                    ok = False
                    break
                if not _types_compatible(lcol, pc):
                    ok = False
                    break
                matched.append(lcol)
            if not ok:
                continue

            columns = [pc.name for pc in pk_cols]
            foreign_columns = list(key_names)
            if tuple(sorted(columns)) in declared_index.get(local_table, set()):
                continue

            # Base confidence: 0.7, plus +0.05 per component column that
            # is non-nullable on both sides (strong signal).
            base = 0.7
            nn_bonus = 0.05 * sum(
                1
                for lc, pc in zip(matched, pk_cols)
                if (not lc.is_nullable) and (not pc.is_nullable)
            )
            same_type_bonus = 0.05 * sum(
                1
                for lc, pc in zip(matched, pk_cols)
                if lc.data_type.strip().lower() == pc.data_type.strip().lower()
            )
            confidence = min(1.0, base + nn_bonus + same_type_bonus)
            # A junction table whose own PK is exactly the composite is a sure match.
            if local_pk_set == set(columns):
                confidence = min(1.0, confidence + 0.05)
            if not is_pk:
                confidence = max(0.0, confidence - _UNIQUE_TARGET_PENALTY)

            out.append(
                InferredForeignKey(
                    table=local_table,
                    columns=columns,
                    foreign_table=foreign_table,
                    foreign_columns=foreign_columns,
                    confidence=round(confidence, 3),
                    method="composite",
                    evidence=[
                        f"composite match on "
                        f"{'PK' if is_pk else 'UNIQUE constraint'} of "
                        f"'{foreign_table}': ({', '.join(foreign_columns)})"
                    ],
                )
            )
    return out


def _apply_sampler(
    c: InferredForeignKey,
    sampler: Sampler,
    opts: InferenceOptions,
    record: Optional[dict[tuple[str, tuple[str, ...], str, tuple[str, ...]], float]] = None,
) -> Optional[InferredForeignKey]:
    """Invoke the sampler for each (local, foreign) column pair and fold
    the result into the candidate's confidence score.

    Per-column overlaps are averaged. A single zero result vetoes the
    whole candidate when ``opts.overlap_veto_on_zero`` is set.
    """
    scores: list[float] = []
    any_zero = False
    any_normalized = False
    for lcol, fcol in zip(c.columns, c.foreign_columns):
        try:
            score = sampler(c.table, lcol, c.foreign_table, fcol)
        except Exception as err:  # noqa: BLE001
            logger.warning(
                "fk_sampler_failed",
                table=c.table,
                column=lcol,
                foreign_table=c.foreign_table,
                error=_masked(sampler, err),
            )
            return c  # keep candidate; sampler noise shouldn't drop it
        if score is None:
            continue
        if score <= 0.0:
            any_zero = True
        if _normalized(score):
            any_normalized = True
        scores.append(score)

    if not scores:
        return c

    avg = sum(scores) / len(scores)
    if record is not None:
        record[_fk_id(c)] = avg  # read by _resolve_shared_keys (#122)
    # Issue #12: say so when the match needed case/whitespace normalization. The
    # candidate is still proposed — it is almost always right — but a reviewer
    # deciding whether to trust it should see that the raw values do not match.
    note = " (matched after normalizing case/whitespace)" if any_normalized else ""
    evidence = list(c.evidence) + [
        f"value overlap avg={avg:.2f} ({len(scores)} cols sampled){note}"
    ]

    if any_zero and opts.overlap_veto_on_zero:
        return None

    bump = 0.0
    if avg >= 0.9:
        bump = 0.15
    elif avg >= 0.5:
        bump = 0.05
    elif avg <= 0.0:
        bump = -0.25

    new_conf = max(0.0, min(1.0, c.confidence + bump))
    return c.model_copy(update={"confidence": round(new_conf, 3), "evidence": evidence})


def _dedupe(candidates: list[InferredForeignKey]) -> list[InferredForeignKey]:
    """Keep the highest-confidence candidate per ``(table, columns, foreign_table)``."""
    best: dict[tuple[str, tuple[str, ...], str], InferredForeignKey] = {}
    for c in candidates:
        key = (c.table, tuple(c.columns), c.foreign_table)
        prior = best.get(key)
        if prior is None or c.confidence > prior.confidence:
            best[key] = c
    return list(best.values())


# ── Concrete PostgreSQL value sampler ───────────────────────────────


class PostgresValueSampler:
    """Sampler that computes FK value-overlap ratios via PostgreSQL.

    One query per (local column, foreign column) pair, and a second one only when
    the first is inconclusive.

    The **local** side is bounded by a ``LIMIT`` CTE (default 10k distinct values);
    the **referenced** side is read whole, because comparing against a sample of the
    parent answers a different question (issue #10). If that strict comparison scores
    below :data:`_STRICT_IS_CONCLUSIVE`, a second query repeats it over
    ``lower(btrim(...))`` on both sides, so a key differing only in case or padding is
    not read as absent (issue #12). This is a *statistical* signal, not a proof — the
    engine treats it as one input alongside the name-based score.

    Usage::

        sampler = PostgresValueSampler(conn_str, schema_name="public", limit=10_000)
        infer_foreign_keys(schema, sampler=sampler)

    The sampler is resilient: any exception from psycopg gets caught
    and surfaced as ``None`` so the name-based score still wins. Call
    :meth:`close` to release the connection.

    **Cost governance is opt-in**, so existing callers behave exactly as before.
    ``max_queries`` caps the queries one sampler runs (later probes return ``None``
    and ``stats["budget_exhausted"]`` says so); ``statement_timeout_s`` has the
    server cancel any single query that runs longer; ``query_tag`` sets
    ``application_name`` so the queries are findable in ``pg_stat_activity``.
    These mirror :class:`SnowflakeValueSampler`, so a caller such as r2g's
    ``suggest-keys`` can govern either source the same way. A failed connection
    is attempted once per sampler, never once per probe; ``stats["connect_failed"]``
    reports it, so "could not connect" is never mistaken for "no key".
    """

    def __init__(
        self,
        connection_string: str,
        *,
        schema_name: str = "public",
        limit: int = 10_000,
        max_queries: Optional[int] = None,
        statement_timeout_s: Optional[int] = None,
        query_tag: Optional[str] = None,
    ) -> None:
        if max_queries is not None and int(max_queries) < 1:
            raise ValueError("max_queries must be at least 1 (or None for no cap)")
        if statement_timeout_s is not None and int(statement_timeout_s) < 1:
            raise ValueError("statement_timeout_s must be at least 1 second (or None)")
        self.connection_string = connection_string
        self.schema_name = schema_name
        self.limit = max(100, int(limit))
        self.max_queries = None if max_queries is None else int(max_queries)
        self.statement_timeout_s = None if statement_timeout_s is None else int(statement_timeout_s)
        self.query_tag = query_tag
        self._conn = None
        self._session_ready = False
        self._connect_error: Optional[str] = None
        self.queries_run = 0
        self.budget_exhausted = False

    @property
    def stats(self) -> dict[str, Any]:
        """What the governor allowed -- the same keys :class:`SnowflakeValueSampler` reports."""
        return {
            "queries_run": self.queries_run,
            "max_queries": self.max_queries,
            "cache_hits": 0,
            "budget_exhausted": self.budget_exhausted,
            "connect_failed": self._connect_error is not None,
        }

    def _conn_lazy(self):
        if self._conn is None:
            import psycopg

            self._conn = psycopg.connect(self.connection_string)
        if not self._session_ready:
            self._session_ready = True
            settings = []
            if self.statement_timeout_s is not None:
                settings.append(("statement_timeout", f"{self.statement_timeout_s * 1000}"))
            if self.query_tag:
                settings.append(("application_name", self.query_tag[:63]))
            if settings:
                # set_config is parameterised, unlike SET. Committed, because Postgres
                # undoes a session SET when its transaction rolls back -- and the first
                # failed probe rolls back. Without the commit the timeout would vanish
                # silently at exactly the moment it starts to matter.
                with self._conn.cursor() as cur:
                    for name, value in settings:
                        cur.execute("SELECT set_config(%s, %s, false)", (name, value))
                self._conn.commit()
        return self._conn

    def _execute(self, query: str, params: tuple, *, what: str) -> Optional[tuple]:
        """Run one governed query and return its first row, or ``None``.

        ``None`` means "could not evaluate": budget spent, no connection, or the
        query failed (including a statement timeout). Every probe goes through here,
        so the budget counts all of them and a failed connection is tried once.
        """
        if self.max_queries is not None and self.queries_run >= self.max_queries:
            if not self.budget_exhausted:
                self.budget_exhausted = True
                logger.warning(
                    "postgres_sampler_budget_exhausted",
                    max_queries=self.max_queries,
                    hint="remaining probes return None",
                )
            return None
        if self._connect_error is not None:
            return None
        try:
            conn = self._conn_lazy()
        except Exception as err:  # noqa: BLE001
            self._connect_error = _masked(self, err)
            logger.warning(
                f"{what}_connect_failed",
                error=self._connect_error,
                hint="remaining probes return None without reconnecting",
            )
            return None
        self.queries_run += 1
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return tuple(row) if row else None
        except Exception as err:  # noqa: BLE001
            logger.warning(f"{what}_query_failed", error=_masked(self, err))
            try:
                conn.rollback()  # a failed statement poisons the transaction otherwise
            except Exception:  # noqa: BLE001
                pass
            return None

    # Doubling an embedded quote is about correctness, not injection (names come from
    # the catalog): a column legitimately named ``a"b`` broke the query, the probe
    # reported "could not evaluate", and that table's key could never be found.
    _qi = staticmethod(quote_ansi)

    def _qt(self, table: str) -> str:
        return f"{self._qi(self.schema_name)}.{self._qi(table)}"

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
        # A reconnect after close() must re-apply the timeout and tag.
        self._session_ready = False

    def __enter__(self) -> "PostgresValueSampler":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __call__(
        self,
        local_table: str,
        local_column: str,
        foreign_table: str,
        foreign_column: str,
    ) -> SamplerResult:
        """Return the fraction of distinct local values present in the
        foreign column, or ``None`` if the query failed."""

        # Issue #10: the local side is bounded (an estimate is fair); the referenced
        # side is not. Comparing against a sampled parent is a different question, and
        # a valid FK into a table larger than the bound would score near zero.
        # Issue #12: a key differing only in case or padding must not read as absent.
        # Normalizing means a second full scan of the referenced column, so it runs
        # only when the strict score leaves the outcome open (_STRICT_IS_CONCLUSIVE).
        def q(norm: bool) -> str:
            # The strict pass costs what 0.9.1's did. NULLIF, not GREATEST: an empty
            # local sample is "not evaluated", never a zero overlap, which vetoes (#52).
            lk = f"lower(btrim({self._qi(local_column)}::text))" if norm else self._qi(local_column)
            fk_ = f"lower(btrim({self._qi(foreign_column)}::text))" if norm else self._qi(foreign_column)
            return f"""
                WITH l AS (
                    SELECT DISTINCT {lk} AS v
                    FROM {self._qt(local_table)}
                    WHERE {self._qi(local_column)} IS NOT NULL
                    LIMIT %s
                ),
                f AS (
                    SELECT DISTINCT {fk_} AS v
                    FROM {self._qt(foreign_table)}
                    WHERE {self._qi(foreign_column)} IS NOT NULL
                )
                SELECT
                    COUNT(*) FILTER (WHERE f.v IS NOT NULL)::float
                        / NULLIF(COUNT(*), 0)::float AS overlap
                FROM l
                LEFT JOIN f ON l.v = f.v
            """  # noqa: S608 - identifiers are quoted with " and schema is from catalog

        row = self._execute(q(False), (self.limit,), what="fk_sampler")
        if not row:
            return None
        if row[0] is None:
            return None  # no non-null local value: nothing to compare, and no budget to spend
        exact = float(row[0])
        if _conclusive(exact):
            return Overlap(exact, normalized=False)
        row = self._execute(q(True), (self.limit,), what="fk_sampler")
        norm = None if not row or row[0] is None else float(row[0])
        return _better(exact, norm)

    # ── Denormalization probes (PRD Phase 11) ──────────────────────

    # ── Key discovery (KeyProbe) ───────────────────────────────────
    #
    # What lets `profile_primary_keys` / `draft_key_overlay` propose keys for a
    # source whose catalog declares none. Until this, `SnowflakeValueSampler` was
    # the only sampler implementing them, so the feature built for keyless schemas
    # could not run on Postgres — see issue #18.
    #
    # The shape is deliberately the same as Snowflake's: screen on a sample (any
    # duplicate or NULL rejects a column conclusively, so a bounded read is enough
    # to say *no*), then confirm the survivors over the whole table (only a full
    # count can say *yes*). Both return ``None`` for "could not evaluate" rather
    # than a guess, which is what keeps a table in `not_evaluated` instead of being
    # reported keyless.

    def _row(self, query: str, params: tuple) -> Optional[tuple]:
        """Run a query and return its first row, or ``None`` if it could not run."""
        return self._execute(query, params, what="key_probe")

    def column_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[dict[str, tuple[int, int, int]]]:
        """``{column: (rows, non_null, distinct)}`` for every column, in one query."""
        if not columns:
            return {}
        cols = [self._qi(c) for c in columns]
        src = f'{self._qt(table)}'
        params: tuple = ()
        if sample:
            src = f"(SELECT {', '.join(cols)} FROM {src} LIMIT %s) AS s"
            params = (self.limit,)
        parts = ["COUNT(*)"] + [f"COUNT({c}), COUNT(DISTINCT {c})" for c in cols]
        row = self._row(f"SELECT {', '.join(parts)} FROM {src}", params)  # noqa: S608
        if row is None:
            return None
        total = int(row[0])
        return {
            name: (total, int(row[1 + 2 * i]), int(row[2 + 2 * i]))
            for i, name in enumerate(columns)
        }

    def combo_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[tuple[int, int, int]]:
        """``(rows, rows with every column non-null, distinct non-null tuples)``."""
        if not columns:
            return None
        cols = [self._qi(c) for c in columns]
        joined = ", ".join(cols)
        not_null = " AND ".join(f"{c} IS NOT NULL" for c in cols)
        limit = " LIMIT %s" if sample else ""
        params: tuple = (self.limit,) if sample else ()
        # Every derived table is aliased: Postgres rejects an unaliased subquery in
        # FROM, where Snowflake accepts one.
        row = self._row(
            f'WITH s AS (SELECT {joined} FROM {self._qt(table)}{limit}) '  # noqa: S608
            "SELECT (SELECT COUNT(*) FROM s), "
            f"(SELECT COUNT(*) FROM s WHERE {not_null}), "
            f"(SELECT COUNT(*) FROM (SELECT DISTINCT {joined} FROM s WHERE {not_null}) AS d)",
            params,
        )
        if row is None:
            return None
        return int(row[0]), int(row[1]), int(row[2])

    def _scalar(self, query: str, params: tuple) -> SamplerResult:
        """Run a bounded scalar query, returning its float value or ``None``."""
        row = self._execute(query, params, what="denorm_sampler")
        if not row or row[0] is None:
            return None
        return float(row[0])

    def distinct_ratio(self, table: str, column: str) -> SamplerResult:
        q = f"""
            WITH s AS (
                SELECT {self._qi(column)} AS v
                FROM {self._qt(table)}
                WHERE {self._qi(column)} IS NOT NULL
                LIMIT %s
            )
            SELECT COUNT(DISTINCT v)::float / NULLIF(COUNT(*), 0)::float FROM s
        """  # noqa: S608 - identifiers are quoted; schema is from the catalog
        return self._scalar(q, (self.limit,))

    def group_single_valued(
        self, table: str, determinant_columns: list[str], dependent_column: str
    ) -> SamplerResult:
        det = ", ".join(self._qi(c) for c in determinant_columns)
        not_null = " AND ".join(f"{self._qi(c)} IS NOT NULL" for c in determinant_columns)
        q = f"""
            WITH s AS (
                SELECT {det}, {self._qi(dependent_column)} AS dep
                FROM {self._qt(table)}
                LIMIT %s
            ),
            g AS (
                SELECT {det}, COUNT(DISTINCT dep) AS dcount
                FROM s
                WHERE {not_null}
                GROUP BY {det}
            )
            SELECT AVG(CASE WHEN dcount <= 1 THEN 1.0 ELSE 0.0 END)::float
            FROM g
        """  # noqa: S608 - identifiers are quoted; schema is from the catalog
        return self._scalar(q, (self.limit,))

    def delimiter_rate(self, table: str, column: str, delimiter: str) -> SamplerResult:
        q = f"""
            WITH s AS (
                SELECT {self._qi(column)} AS v
                FROM {self._qt(table)}
                WHERE {self._qi(column)} IS NOT NULL
                LIMIT %s
            )
            SELECT AVG(CASE WHEN strpos(v::text, %s) > 0 THEN 1.0 ELSE 0.0 END)::float
            FROM s
        """  # noqa: S608 - identifiers are quoted; schema is from the catalog
        return self._scalar(q, (self.limit, delimiter))


# ── Shared SQL sampler plumbing ──────────────────────────────────────


_S = TypeVar("_S", bound="_SqlSampler")


class _Governed:
    """The query governor the SQL samplers and the CSV sampler share (#18).

    The same knobs and ``stats`` keys as :class:`PostgresValueSampler`, opt-in like
    them: with all three left ``None`` nothing is capped, timed or tagged.
    """

    _log_name = "sampler"
    # Class-level defaults: a sampler built without its constructor (r2g's subclass, a
    # test's ``__new__``) is simply ungoverned rather than broken.
    max_queries: Optional[int] = None
    statement_timeout_s: Optional[int] = None
    query_tag: Optional[str] = None
    _connect_error: Optional[str] = None
    queries_run: int = 0
    budget_exhausted: bool = False

    def _init_governor(
        self,
        max_queries: Optional[int],
        statement_timeout_s: Optional[int],
        query_tag: Optional[str],
    ) -> None:
        if max_queries is not None and int(max_queries) < 1:
            raise ValueError("max_queries must be at least 1 (or None for no cap)")
        if statement_timeout_s is not None and int(statement_timeout_s) < 1:
            raise ValueError("statement_timeout_s must be at least 1 second (or None)")
        self.max_queries = None if max_queries is None else int(max_queries)
        self.statement_timeout_s = None if statement_timeout_s is None else int(statement_timeout_s)
        self.query_tag = query_tag
        self._connect_error = None
        self.queries_run = 0
        self.budget_exhausted = False

    @property
    def stats(self) -> dict[str, Any]:
        """What the governor allowed -- the same keys :class:`PostgresValueSampler` reports."""
        return {
            "queries_run": self.queries_run,
            "max_queries": self.max_queries,
            "cache_hits": 0,
            "budget_exhausted": self.budget_exhausted,
            "connect_failed": self._connect_error is not None,
        }

    def _budget_spent(self) -> bool:
        """Is the query budget spent? Says so once, in the log."""
        if self.max_queries is None or self.queries_run < self.max_queries:
            return False
        if not self.budget_exhausted:
            self.budget_exhausted = True
            logger.warning(
                f"{self._log_name}_budget_exhausted",
                max_queries=self.max_queries,
                query_tag=self.query_tag,
                hint="remaining probes return None",
            )
        return True


class _SqlSampler(_Governed):
    """Connection plumbing, governance and key discovery the SQL value samplers share.

    A subclass supplies ``_conn_lazy`` and its dialect's SQL, and calls
    :meth:`_init_governor` from its constructor. :meth:`_row` runs one query and returns
    the first row, or ``None`` when it could not connect or run (logged as
    ``<_log_name>_connect_failed`` / ``_query_failed``): a probe that cannot measure
    answers "not evaluated", never a number (#59). :meth:`_two_pass` is the
    strict-then-normalized overlap decision (#12). Postgres and Snowflake keep their own
    governed query paths.

    **Governance** (#18), the same as Postgres's and opt-in like it: ``max_queries`` caps
    the queries one sampler runs, every probe included (later probes return ``None``,
    and ``stats["budget_exhausted"]`` says so); ``statement_timeout_s`` stops any query
    that runs longer, by whatever means the engine has; ``query_tag`` names the session
    where the engine can show one, and is always on this sampler's log events. A failed
    connection is attempted once per sampler, and ``stats["connect_failed"]`` reports it.

    **Key discovery** (``column_stats`` / ``combo_stats``, #18) is written once here, in
    Postgres's shape: screen on the first ``limit`` rows (a duplicate or a NULL there
    rejects a column conclusively), confirm survivors over the whole table (only a full
    count can say *yes*), and return ``None`` for "could not evaluate", which keeps a
    table in `not_evaluated` instead of calling it keyless. A dialect overrides only
    :meth:`_key_sample` (how to read the first rows), :meth:`_key_expr` (how a value is
    compared: never by the server's collation, as the overlap probes are not) and
    :attr:`_count` (the counting function).
    """

    #: Prefix of this sampler's log events.
    _log_name = "sql_sampler"
    _conn: Any = None
    #: The counting function. SQL Server's ``COUNT`` is a 32-bit int, which a sum over a
    #: large table overflows.
    _count = "COUNT"
    _qi: Callable[[str], str]
    limit: int

    def _conn_lazy(self) -> Any:  # pragma: no cover - every subclass overrides it
        raise NotImplementedError

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    def __enter__(self: _S) -> _S:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _fetch_first(self, conn: Any, query: str, params: tuple) -> Optional[tuple]:
        """The first row of ``query``, through a DB-API cursor."""
        cur = conn.cursor()
        try:
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)
            row = cur.fetchone()
        finally:
            cur.close()
        return tuple(row) if row else None

    def _interrupt_after(self, conn: Any) -> Optional[threading.Timer]:
        """Start whatever stops a query at ``statement_timeout_s``, if the engine needs one.

        Server engines set the timeout on the session when they connect, so the default
        starts nothing.
        """
        return None

    def _row(self, query: str, params: tuple) -> Optional[tuple]:
        """Run one governed query and return its first row, or ``None``.

        ``None`` means "could not evaluate": budget spent, no connection, or the query
        failed or ran past ``statement_timeout_s``. Every probe goes through here, so the
        budget counts all of them.
        """
        if self._budget_spent() or self._connect_error is not None:
            return None
        try:
            conn = self._conn_lazy()
        except Exception as err:  # noqa: BLE001
            self._connect_error = _masked(self, err)
            logger.warning(
                f"{self._log_name}_connect_failed",
                error=self._connect_error,
                query_tag=self.query_tag,
                hint="remaining probes return None without reconnecting",
            )
            return None
        self.queries_run += 1
        timer = self._interrupt_after(conn)
        try:
            return self._fetch_first(conn, query, params)
        except Exception as err:  # noqa: BLE001
            logger.warning(
                f"{self._log_name}_query_failed",
                error=_masked(self, err),
                query_tag=self.query_tag,
            )
            self._after_failure(conn)
            return None
        finally:
            if timer is not None:
                timer.cancel()

    def _after_failure(self, conn: Any) -> None:
        """Leave the connection usable after a failed query. Most engines need nothing."""
        return None

    # ── Key discovery (KeyProbe, #18) ──────────────────────────────

    def _qt(self, table: str) -> str:  # pragma: no cover - every subclass overrides it
        raise NotImplementedError

    def _limit(self) -> tuple[str, tuple]:  # pragma: no cover - every subclass overrides it
        raise NotImplementedError

    def _key_sample(self, table: str, cols: list[str]) -> tuple[str, tuple]:
        """The first ``limit`` rows of ``cols``, as an aliased FROM item, and its params."""
        limit, params = self._limit()
        return f"(SELECT {', '.join(cols)} FROM {self._qt(table)} {limit}) AS s", params

    def _key_expr(self, col: str) -> str:
        """How a value is compared for uniqueness. Default: as stored."""
        return col

    def _key_source(self, table: str, cols: list[str], sample: bool) -> tuple[str, tuple]:
        return self._key_sample(table, cols) if sample else (self._qt(table), ())

    def column_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[dict[str, tuple[int, int, int]]]:
        """``{column: (rows, non_null, distinct)}`` for every column, in one query."""
        if not columns:
            return {}
        cols = [self._qi(c) for c in columns]
        src, params = self._key_source(table, cols, sample)
        n = self._count
        parts = [f"{n}(*)"] + [f"{n}({c}), {n}(DISTINCT {self._key_expr(c)})" for c in cols]
        row = self._row(f"SELECT {', '.join(parts)} FROM {src}", params)  # noqa: S608
        if row is None:
            return None
        total = int(row[0])
        return {
            name: (total, int(row[1 + 2 * i]), int(row[2 + 2 * i]))
            for i, name in enumerate(columns)
        }

    def combo_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[tuple[int, int, int]]:
        """``(rows, rows with every column non-null, distinct non-null tuples)``.

        One pass: group the rows by the columns, then count. A group with a NULL in it
        counts its rows but is not a distinct key. Reading the sample once also means
        all three numbers describe the same rows, which a ``LIMIT`` without ``ORDER BY``
        read three times would not promise. The grouped values get aliases of their
        own, so no column name can collide with them.
        """
        if not columns:
            return None
        cols = [self._qi(c) for c in columns]
        src, params = self._key_source(table, cols, sample)
        exprs = [self._key_expr(c) for c in cols]
        keys = [self._qi(f"rsa_k{i}") for i in range(len(cols))]
        rows = self._qi("rsa_rows")
        every = " AND ".join(f"{k} IS NOT NULL" for k in keys)
        picked = ", ".join(f"{e} AS {k}" for e, k in zip(exprs, keys))
        row = self._row(
            f"SELECT SUM({rows}), SUM(CASE WHEN {every} THEN {rows} ELSE 0 END), "  # noqa: S608
            f"SUM(CASE WHEN {every} THEN 1 ELSE 0 END) "
            f"FROM (SELECT {picked}, {self._count}(*) AS {rows} FROM {src} "
            f"GROUP BY {', '.join(exprs)}) AS g",
            params,
        )
        if row is None:
            return None
        return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)

    def _scalar(self, query: str, params: tuple) -> SamplerResult:
        row = self._row(query, params)
        if not row or row[0] is None:
            return None
        return float(row[0])

    @staticmethod
    def _two_pass(run: Callable[[bool], Optional[float]]) -> SamplerResult:
        """Strict overlap, then the normalized one only when the strict is inconclusive.

        ``None`` from the strict pass (a failed query, or no non-null local value) means
        the pair was not evaluated, which is not a zero: zero is the veto (#52).
        """
        exact = run(False)
        if exact is None:
            return None
        if _conclusive(exact):
            return Overlap(exact, normalized=False)
        return _better(exact, run(True))


class _DerivedTableSampler(_SqlSampler):
    """The MySQL and Databricks measurements, written once (#59).

    Neither has a ``FILTER (WHERE …)`` aggregate, so the overlap fraction is a
    ``SUM(CASE WHEN …)`` over a ``LEFT JOIN`` of two distinct-valued derived tables; only
    the local side is bounded (#10). The dialects differ in four places, and a subclass
    overrides only those: :meth:`_qt` (table name), :meth:`_as_text` (text cast),
    :meth:`_limit` (row cap and its parameters) and :attr:`_strict_on` (the strict join).
    """

    #: The strict pass's join condition. The normalized pass has folded case already.
    _strict_on = "l.v = f.v"
    schema_name: str
    limit: int

    _qi = staticmethod(quote_backtick)

    def _qt(self, table: str) -> str:
        return f"{self._qi(self.schema_name)}.{self._qi(table)}"

    def _as_text(self, expr: str) -> str:
        return f"CAST({expr} AS CHAR)"

    def _limit(self) -> tuple[str, tuple]:
        return "LIMIT %s", (self.limit,)

    def __call__(
        self,
        local_table: str,
        local_column: str,
        foreign_table: str,
        foreign_column: str,
    ) -> SamplerResult:
        """Return the fraction of distinct local values present in the
        foreign column, or ``None`` if the query failed."""
        # Issue #10: the local side is bounded (an estimate is fair); the referenced
        # side is not. Comparing against a sampled parent is a different question, and
        # a valid FK into a table larger than the bound would score near zero.
        # Issue #12: a key differing only in case or padding must not read as absent.
        # The normalized pass is a second scan of the referenced column, so it runs
        # only when the strict score leaves the outcome open.
        lc, fc = self._qi(local_column), self._qi(foreign_column)
        limit, params = self._limit()

        def run(norm: bool) -> Optional[float]:
            lk = f"LOWER(TRIM({self._as_text(lc)}))" if norm else lc
            fk_ = f"LOWER(TRIM({self._as_text(fc)}))" if norm else fc
            on = "l.v = f.v" if norm else self._strict_on
            q = f"""
                SELECT SUM(CASE WHEN f.v IS NOT NULL THEN 1 ELSE 0 END)
                           / GREATEST(COUNT(*), 1) AS overlap
                FROM (
                    SELECT DISTINCT {lk} AS v
                    FROM {self._qt(local_table)}
                    WHERE {lc} IS NOT NULL
                    {limit}
                ) l
                LEFT JOIN (
                    SELECT DISTINCT {fk_} AS v
                    FROM {self._qt(foreign_table)}
                    WHERE {fc} IS NOT NULL
                ) f ON {on}
            """  # noqa: S608 - identifiers are backtick-quoted; the limit is an int we own
            row = self._row(q, params)
            return None if not row or row[0] is None else float(row[0])

        return self._two_pass(run)

    # ── Denormalization probes (PRD Phase 11) ──────────────────────

    def distinct_ratio(self, table: str, column: str) -> SamplerResult:
        limit, params = self._limit()
        q = f"""
            SELECT COUNT(DISTINCT v) / NULLIF(COUNT(*), 0) AS ratio
            FROM (
                SELECT {self._qi(column)} AS v
                FROM {self._qt(table)}
                WHERE {self._qi(column)} IS NOT NULL
                {limit}
            ) s
        """  # noqa: S608 - identifiers are backtick-quoted; the limit is an int we own
        return self._scalar(q, params)

    def group_single_valued(
        self, table: str, determinant_columns: list[str], dependent_column: str
    ) -> SamplerResult:
        limit, params = self._limit()
        det = ", ".join(self._qi(c) for c in determinant_columns)
        not_null = " AND ".join(f"{self._qi(c)} IS NOT NULL" for c in determinant_columns)
        q = f"""
            SELECT AVG(CASE WHEN dcount <= 1 THEN 1.0 ELSE 0.0 END) AS frac
            FROM (
                SELECT COUNT(DISTINCT dep) AS dcount
                FROM (
                    SELECT {det}, {self._qi(dependent_column)} AS dep
                    FROM {self._qt(table)}
                    {limit}
                ) s
                WHERE {not_null}
                GROUP BY {det}
            ) g
        """  # noqa: S608 - identifiers are backtick-quoted; the limit is an int we own
        return self._scalar(q, params)

    def delimiter_rate(self, table: str, column: str, delimiter: str) -> SamplerResult:
        limit, params = self._limit()
        q = f"""
            SELECT AVG(CASE WHEN LOCATE(%s, v) > 0 THEN 1.0 ELSE 0.0 END) AS rate
            FROM (
                SELECT {self._qi(column)} AS v
                FROM {self._qt(table)}
                WHERE {self._qi(column)} IS NOT NULL
                {limit}
            ) s
        """  # noqa: S608 - identifiers are backtick-quoted; the limit is an int we own
        return self._scalar(q, (delimiter, *params))


# ── Concrete MySQL value sampler ────────────────────────────────────


class MySQLValueSampler(_DerivedTableSampler):
    """Sampler that computes FK value-overlap ratios via MySQL / MariaDB.

    The MySQL analog of :class:`PostgresValueSampler`; its SQL is
    :class:`_DerivedTableSampler`'s (default 10k rows on the local side).

    The database to query is taken from the connection string's path
    component; a non-default ``schema_name`` overrides it. The sampler is
    resilient: any driver error is logged and surfaced as ``None`` so the
    name-based score still wins. Call :meth:`close` to release the connection.

    Discovers keys and is governed as :class:`_SqlSampler` describes (#18): values are
    compared as bytes, never by the collation; ``statement_timeout_s`` is the session's
    ``max_execution_time``; ``query_tag`` is the connection's ``program_name``
    attribute. The connection autocommits, so no probe leaves a lock behind.
    """

    _log_name = "mysql_sampler"
    # BINARY on the strict join so the measurement does not depend on the server's
    # collation, which is often case-insensitive.
    _strict_on = "BINARY l.v = BINARY f.v"

    def __init__(
        self,
        connection_string: str,
        *,
        schema_name: str = "",
        limit: int = 10_000,
        max_queries: Optional[int] = None,
        statement_timeout_s: Optional[int] = None,
        query_tag: Optional[str] = None,
    ) -> None:
        from .connectors.mysql import _DEFAULT_SCHEMA_SENTINELS, _parse_mysql_url

        self.connection_string = connection_string
        self.limit = max(100, int(limit))
        self._connect_params = _parse_mysql_url(connection_string)
        if schema_name in _DEFAULT_SCHEMA_SENTINELS:
            self.schema_name = self._connect_params["database"]
        else:
            self.schema_name = schema_name
            self._connect_params["database"] = schema_name
        self._conn = None
        self._init_governor(max_queries, statement_timeout_s, query_tag)

    def _conn_lazy(self):
        if self._conn is None:
            from .connectors.mysql import _load_pymysql

            pymysql = _load_pymysql()
            extra: dict[str, Any] = {}
            if self.query_tag:
                # A connection attribute: performance_schema.session_connect_attrs shows it.
                extra["program_name"] = self.query_tag[:64]
            # Autocommit: every probe only reads, and without it the driver leaves a
            # transaction open after the first one, holding a metadata lock on each
            # table read until the sampler closes -- an ALTER TABLE on any of them
            # waits that long. Found running the key probes live (#18).
            conn = pymysql.connect(**self._connect_params, autocommit=True, **extra)
            if self.statement_timeout_s is not None:
                # Applies to SELECT, which is every probe. Milliseconds.
                cur = conn.cursor()
                try:
                    cur.execute(
                        "SET SESSION max_execution_time = %s", (self.statement_timeout_s * 1000,)
                    )
                finally:
                    cur.close()
            self._conn = conn
        return self._conn

    def _key_expr(self, col: str) -> str:
        # Bytes, not the collation: a case-insensitive server would otherwise call
        # 'abc' and 'ABC' one value, and a key that is unique everywhere else not one.
        return f"CAST({col} AS BINARY)"


# ── Concrete SQL Server value sampler ───────────────────────────────


class SQLServerValueSampler(_SqlSampler):
    """Sampler that computes FK value-overlap ratios via Microsoft SQL Server.

    The SQL Server analog of :class:`MySQLValueSampler`, using T-SQL ``TOP (n)``
    (no ``LIMIT``), bracket-quoted identifiers, and ``CAST(... AS FLOAT)`` for
    the overlap fraction. The schema namespace is taken from ``schema_name``
    (the historical ``public`` default folds to ``dbo``); the database comes
    from the connection string. Driver errors are logged and surfaced as
    ``None`` so the name-based score still wins.

    Discovers keys and is governed as :class:`_SqlSampler` describes (#18): values are
    compared as bytes, never by the collation; ``statement_timeout_s`` is pymssql's
    query timeout; ``query_tag`` is the session's program name (``APP_NAME()``).
    A failed query is followed by a fresh connection, since a timeout kills this one.
    """

    def __init__(
        self,
        connection_string: str,
        *,
        schema_name: str = "dbo",
        limit: int = 10_000,
        max_queries: Optional[int] = None,
        statement_timeout_s: Optional[int] = None,
        query_tag: Optional[str] = None,
    ) -> None:
        from .connectors.mssql import _DEFAULT_SCHEMA_SENTINELS, _parse_mssql_url

        self.connection_string = connection_string
        self.limit = max(100, int(limit))
        self._connect_params = _parse_mssql_url(connection_string)
        self.schema_name = "dbo" if schema_name in _DEFAULT_SCHEMA_SENTINELS else schema_name
        self._conn = None
        self._init_governor(max_queries, statement_timeout_s, query_tag)

    _log_name = "sqlserver_sampler"
    _count = "COUNT_BIG"

    def _conn_lazy(self):
        if self._conn is None:
            from .connectors.mssql import _load_pymssql

            pymssql = _load_pymssql()
            extra: dict[str, Any] = {}
            if self.statement_timeout_s is not None:
                extra["timeout"] = self.statement_timeout_s  # pymssql's query timeout
            if self.query_tag:
                # The session's program name: APP_NAME() and sys.dm_exec_sessions show it.
                extra["appname"] = self.query_tag[:128]
            self._conn = pymssql.connect(**self._connect_params, **extra)
        return self._conn

    _qi = staticmethod(quote_bracket)

    def _after_failure(self, conn: Any) -> None:
        # pymssql's query timeout kills the connection ("DBPROCESS is dead"), and every
        # later probe would fail with "Not connected". So a failed query is followed by
        # a fresh connection on the next probe; a reconnect is cheap beside a lost run.
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._conn = None

    def _qt(self, table: str) -> str:
        return f"{self._qi(self.schema_name)}.{self._qi(table)}"

    def _key_sample(self, table: str, cols: list[str]) -> tuple[str, tuple]:
        return f"(SELECT TOP (%s) {', '.join(cols)} FROM {self._qt(table)}) AS s", (self.limit,)

    def _key_expr(self, col: str) -> str:
        # Bytes, not the collation, which is usually case-insensitive; and bytes keep a
        # trailing space, which SQL Server's string comparison pads away. A value longer
        # than 8000 bytes is cut, which can only merge two values: a key may be missed,
        # never invented.
        return f"CAST({col} AS VARBINARY(8000))"

    def __call__(
        self,
        local_table: str,
        local_column: str,
        foreign_table: str,
        foreign_column: str,
    ) -> SamplerResult:
        """Return the fraction of distinct local values present in the
        foreign column, or ``None`` if the query failed."""
        s = self._qi(self.schema_name)
        # Issue #10: the local side is bounded (an estimate is fair); the referenced
        # side is not. Comparing against a sampled parent is a different question, and
        # a valid FK into a table larger than the bound would score near zero.
        # Issue #12: a key differing only in case or padding must not read as absent.
        # The strict pass forces a binary collation because SQL Server databases are
        # frequently created case-insensitive, and the answer must not depend on that.
        # Note this controls *case* only: SQL Server blank-pads when comparing strings
        # regardless of collation, so a trailing-space difference matches on the strict
        # pass here while it does not on Postgres. The normalized pass is what makes
        # the two engines agree; it runs only when the strict score leaves the outcome
        # open, because it is a second scan of the referenced column.
        def q(norm: bool) -> str:
            lc, fc = self._qi(local_column), self._qi(foreign_column)
            cast = "CAST({} AS NVARCHAR(MAX))"
            lk = f"LOWER(LTRIM(RTRIM({cast.format(lc)})))" if norm else lc
            fk_ = f"LOWER(LTRIM(RTRIM({cast.format(fc)})))" if norm else fc
            # A binary collation on the strict join so the measurement does not depend
            # on the database's collation; the normalized pass has folded case away.
            bin2 = "COLLATE Latin1_General_BIN2"
            on = (
                "l.v = f.v"
                if norm
                else f"{cast.format('l.v')} {bin2} = {cast.format('f.v')} {bin2}"
            )
            return f"""
                SELECT CAST(SUM(CASE WHEN f.v IS NOT NULL THEN 1 ELSE 0 END) AS FLOAT)
                           / NULLIF(COUNT(*), 0) AS overlap
                FROM (
                    SELECT DISTINCT TOP (%s) {lk} AS v
                    FROM {s}.{self._qi(local_table)}
                    WHERE {lc} IS NOT NULL
                ) l
                LEFT JOIN (
                    SELECT DISTINCT {fk_} AS v
                    FROM {s}.{self._qi(foreign_table)}
                    WHERE {fc} IS NOT NULL
                ) f ON {on}
            """  # noqa: S608 - identifiers are bracket-quoted; schema is from the catalog

        def run(norm: bool) -> Optional[float]:
            row = self._row(q(norm), (self.limit,))
            return None if not row or row[0] is None else float(row[0])

        return self._two_pass(run)

    # ── Denormalization probes (PRD Phase 11) ──────────────────────

    def distinct_ratio(self, table: str, column: str) -> SamplerResult:
        s = self._qi(self.schema_name)
        q = f"""
            SELECT CAST(COUNT(DISTINCT v) AS FLOAT) / NULLIF(COUNT(*), 0) AS ratio
            FROM (
                SELECT TOP (%s) {self._qi(column)} AS v
                FROM {s}.{self._qi(table)}
                WHERE {self._qi(column)} IS NOT NULL
            ) l
        """  # noqa: S608 - identifiers are bracket-quoted; schema is from the catalog
        return self._scalar(q, (self.limit,))

    def group_single_valued(
        self, table: str, determinant_columns: list[str], dependent_column: str
    ) -> SamplerResult:
        s = self._qi(self.schema_name)
        det = ", ".join(self._qi(c) for c in determinant_columns)
        not_null = " AND ".join(f"{self._qi(c)} IS NOT NULL" for c in determinant_columns)
        q = f"""
            SELECT AVG(CAST(CASE WHEN dcount <= 1 THEN 1.0 ELSE 0.0 END AS FLOAT)) AS frac
            FROM (
                SELECT COUNT(DISTINCT dep) AS dcount
                FROM (
                    SELECT TOP (%s) {det}, {self._qi(dependent_column)} AS dep
                    FROM {s}.{self._qi(table)}
                ) l
                WHERE {not_null}
                GROUP BY {det}
            ) g
        """  # noqa: S608 - identifiers are bracket-quoted; schema is from the catalog
        return self._scalar(q, (self.limit,))

    def delimiter_rate(self, table: str, column: str, delimiter: str) -> SamplerResult:
        s = self._qi(self.schema_name)
        q = f"""
            SELECT AVG(CAST(CASE WHEN CHARINDEX(%s, v) > 0 THEN 1.0 ELSE 0.0 END AS FLOAT)) AS rate
            FROM (
                SELECT TOP (%s) {self._qi(column)} AS v
                FROM {s}.{self._qi(table)}
                WHERE {self._qi(column)} IS NOT NULL
            ) l
        """  # noqa: S608 - identifiers are bracket-quoted; schema is from the catalog
        return self._scalar(q, (delimiter, self.limit))


# ── Concrete Databricks value sampler ───────────────────────────────


class DatabricksValueSampler(_DerivedTableSampler):
    """Sampler that computes FK value-overlap ratios via Databricks SQL.

    Value overlap matters more on Databricks than anywhere else: Unity Catalog
    never enforces primary/foreign keys, so a declared FK is unvalidated and an
    undeclared one is invisible to the catalog. Sampling is the only evidence
    that two columns actually join.

    The SQL is :class:`_DerivedTableSampler`'s, as for MySQL. Tables are
    addressed with Unity Catalog's three-level ``catalog.schema.table`` name.
    Row limits are inlined rather than bound, because Spark SQL requires a
    constant in ``LIMIT``; they are ints under our control, never user text.

    Any driver error is logged and surfaced as ``None`` so the name-based score
    still wins. Call :meth:`close` to release the connection.

    Discovers keys and is governed as :class:`_SqlSampler` describes (#18):
    ``statement_timeout_s`` is the session's ``STATEMENT_TIMEOUT``; ``query_tag`` is
    on the log events only. Spark compares strings by their bytes, so values are
    compared as stored.
    """

    _log_name = "databricks_sampler"

    def __init__(
        self,
        connection_string: str,
        *,
        schema_name: str = "",
        limit: int = 10_000,
        max_queries: Optional[int] = None,
        statement_timeout_s: Optional[int] = None,
        query_tag: Optional[str] = None,
    ) -> None:
        from .connectors.databricks_source import (
            _DEFAULT_SCHEMA_SENTINELS,
            _parse_databricks_url,
        )

        self.connection_string = connection_string
        self.limit = max(100, int(limit))
        parts = _parse_databricks_url(connection_string)
        self._connect_params = {
            "server_hostname": parts["server_hostname"],
            "http_path": parts["http_path"],
            "access_token": parts["access_token"],
        }
        self.catalog = parts["catalog"]
        self.schema_name = (
            parts["schema"] if schema_name in _DEFAULT_SCHEMA_SENTINELS else schema_name
        )
        self._conn = None
        self._init_governor(max_queries, statement_timeout_s, query_tag)

    def _conn_lazy(self):
        if self._conn is None:
            from .connectors.databricks_source import _load_databricks

            dbsql = _load_databricks()
            conn = dbsql.connect(
                catalog=self.catalog, schema=self.schema_name, **self._connect_params
            )
            if self.statement_timeout_s is not None:
                # Databricks SQL's session parameter, in seconds. The tag is on the log
                # events only: this sampler names no session.
                cur = conn.cursor()
                try:
                    cur.execute(f"SET STATEMENT_TIMEOUT = {int(self.statement_timeout_s)}")
                finally:
                    cur.close()
            self._conn = conn
        return self._conn

    def _qt(self, table: str) -> str:
        """Fully-qualified ``catalog.schema.table``."""
        return f"{self._qi(self.catalog)}.{self._qi(self.schema_name)}.{self._qi(table)}"

    def _as_text(self, expr: str) -> str:
        return f"CAST({expr} AS STRING)"

    def _limit(self) -> tuple[str, tuple]:
        return f"LIMIT {int(self.limit)}", ()


# ── Concrete DuckDB value sampler ───────────────────────────────────


class DuckDbValueSampler(_SqlSampler):
    """Sampler that computes FK value-overlap and denormalization probes via DuckDB.

    DuckDB is this project's always-on engine (see the testing matrix in
    ``docs/IMPLEMENTATION-PLAN.md``): embedded, server-less, and speaking a
    Postgres-shaped dialect. That makes it the one place the sampler *SQL* can be
    executed for real in ordinary CI, with no Docker and no cloud account.

    That matters more than it sounds. Every other sampler is covered only by mock
    cursors primed to return a canned number, which verifies the plumbing and not
    one character of the SQL — and precisely that gap let two of the CSV probes ship
    a ``TypeError`` on their first contact with real data.

    Parameters are bound (DuckDB uses ``?``), identifiers are double-quoted, and any
    driver error is logged and surfaced as ``None`` so a failed measurement degrades
    to "not evaluated" rather than a wrong answer.

    It also discovers keys from the data (:class:`_SqlSampler`, #18): DuckDB is the
    engine this project uses for files, which declare no keys at all. Governed as
    :class:`_SqlSampler` describes; ``statement_timeout_s`` interrupts the query from a
    timer, and an embedded engine has no server session to tag, so ``query_tag`` is on
    the log events only.
    """

    def __init__(
        self,
        connection_string: str,
        *,
        schema_name: str = "main",
        limit: int = 10_000,
        max_queries: Optional[int] = None,
        statement_timeout_s: Optional[int] = None,
        query_tag: Optional[str] = None,
    ) -> None:
        from .connectors.duckdb_source import _DEFAULT_SCHEMA_SENTINELS

        self.connection_string = connection_string
        self.schema_name = (
            "main" if schema_name in _DEFAULT_SCHEMA_SENTINELS else schema_name
        )
        self.limit = max(100, int(limit))
        self._conn = None
        self._init_governor(max_queries, statement_timeout_s, query_tag)

    def _conn_lazy(self):
        if self._conn is None:
            from .connectors.duckdb_source import _load_duckdb

            duckdb = _load_duckdb()
            self._conn = duckdb.connect(self.connection_string, read_only=True)
        return self._conn

    _log_name = "duckdb_sampler"

    _qi = staticmethod(quote_ansi)

    # ── Dialect hooks: everything below them is shared with SqliteValueSampler ──

    def _as_text(self, expr: str) -> str:
        return f"CAST({expr} AS VARCHAR)"

    def _ratio(self, numerator: str, denominator: str) -> str:
        return f"{numerator}::DOUBLE / NULLIF({denominator}, 0)::DOUBLE"

    def _real(self, expr: str) -> str:
        return f"({expr})::DOUBLE"

    def _contains(self, value: str, needle: str) -> str:
        return f"strpos({value}, {needle}) > 0"

    def _qt(self, table: str) -> str:
        return f"{self._qi(self.schema_name)}.{self._qi(table)}"

    def _fetch_first(self, conn: Any, query: str, params: tuple) -> Optional[tuple]:
        row = conn.execute(query, params).fetchone() if params else conn.execute(query).fetchone()
        return tuple(row) if row else None

    def _limit(self) -> tuple[str, tuple]:
        return "LIMIT ?", (self.limit,)

    def _interrupt_after(self, conn: Any) -> Optional[threading.Timer]:
        """An embedded engine has no server-side timeout, so a timer interrupts the query.

        Both engines stop a running query when ``interrupt()`` is called from another
        thread, leave the connection usable, and ignore an interrupt that arrives after
        the query has finished.
        """
        if self.statement_timeout_s is None:
            return None
        timer = threading.Timer(self.statement_timeout_s, conn.interrupt)
        timer.daemon = True
        timer.start()
        return timer

    def __call__(
        self,
        local_table: str,
        local_column: str,
        foreign_table: str,
        foreign_column: str,
    ) -> SamplerResult:
        """Fraction of distinct local values present in the foreign column."""
        # Issue #10: the local side is bounded (an estimate is fair); the referenced
        # side is not. Comparing against a sampled parent is a different question, and
        # a valid FK into a table larger than the bound would score near zero.
        # Issue #12: a key differing only in case or padding must not read as absent.
        # The normalized pass rescans the referenced column, so it runs only when the
        # strict score leaves the outcome open (_STRICT_IS_CONCLUSIVE).
        lc, fc = self._qi(local_column), self._qi(foreign_column)

        def run(norm: bool) -> Optional[float]:
            lk = f"lower(trim({self._as_text(lc)}))" if norm else lc
            fk_ = f"lower(trim({self._as_text(fc)}))" if norm else fc
            share = self._ratio("COUNT(*) FILTER (WHERE f.v IS NOT NULL)", "COUNT(*)")
            q = f"""
                WITH l AS (
                    SELECT DISTINCT {lk} AS v
                    FROM {self._qt(local_table)}
                    WHERE {lc} IS NOT NULL
                    LIMIT ?
                ),
                f AS (
                    SELECT DISTINCT {fk_} AS v
                    FROM {self._qt(foreign_table)}
                    WHERE {fc} IS NOT NULL
                )
                SELECT {share}
                FROM l LEFT JOIN f ON l.v = f.v
            """  # noqa: S608 - identifiers are quoted; limits are bound ints we own
            row = self._row(q, (self.limit,))
            return None if not row or row[0] is None else float(row[0])

        return self._two_pass(run)

    # ── Denormalization probes ─────────────────────────────────────

    def distinct_ratio(self, table: str, column: str) -> SamplerResult:
        q = f"""
            WITH s AS (
                SELECT {self._qi(column)} AS v
                FROM {self._qt(table)}
                WHERE {self._qi(column)} IS NOT NULL
                LIMIT ?
            )
            SELECT {self._ratio("COUNT(DISTINCT v)", "COUNT(*)")} FROM s
        """  # noqa: S608 - identifiers are quoted; limit is a bound int we own
        return self._scalar(q, (self.limit,))

    def group_single_valued(
        self, table: str, determinant_columns: list[str], dependent_column: str
    ) -> SamplerResult:
        det = ", ".join(self._qi(c) for c in determinant_columns)
        not_null = " AND ".join(f"{self._qi(c)} IS NOT NULL" for c in determinant_columns)
        single = self._real("AVG(CASE WHEN dcount <= 1 THEN 1.0 ELSE 0.0 END)")
        q = f"""
            WITH s AS (
                SELECT {det}, {self._qi(dependent_column)} AS dep
                FROM {self._qt(table)}
                LIMIT ?
            ),
            g AS (
                SELECT {det}, COUNT(DISTINCT dep) AS dcount
                FROM s WHERE {not_null} GROUP BY {det}
            )
            SELECT {single}
            FROM g
        """  # noqa: S608 - identifiers are quoted; limit is a bound int we own
        return self._scalar(q, (self.limit,))

    def delimiter_rate(self, table: str, column: str, delimiter: str) -> SamplerResult:
        has = self._contains(self._as_text("v"), "?")  # strpos/instr refuse a non-text column
        rate = self._real(f"AVG(CASE WHEN {has} THEN 1.0 ELSE 0.0 END)")
        q = f"""
            WITH s AS (
                SELECT {self._qi(column)} AS v
                FROM {self._qt(table)}
                WHERE {self._qi(column)} IS NOT NULL
                LIMIT ?
            )
            SELECT {rate}
            FROM s
        """  # noqa: S608 - identifiers are quoted; limit is a bound int we own
        return self._scalar(q, (self.limit, delimiter))


class SqliteValueSampler(DuckDbValueSampler):
    """The DuckDB sampler's measurements, in SQLite's dialect, over a read-only file.

    SQLite takes the same bound ``?`` parameters and ``main.table`` names, and supports
    ``COUNT(*) FILTER (WHERE ...)``; only the identifier quoting, the casts,
    ``GREATEST`` and ``strpos`` differ, so those are all this class changes.
    A SQLite file has one schema, so ``schema_name`` is always ``main``.
    """

    _log_name = "sqlite_sampler"
    # Backticks, not double quotes: SQLite reads a double-quoted name that matches no
    # column as a string literal, so a missing column measured as a constant instead
    # of failing -- and a one-row table's constant even looked like a unique key (#18).
    # A backtick-quoted name never falls back.
    _qi = staticmethod(quote_backtick)

    def __init__(
        self,
        connection_string: str,
        *,
        schema_name: str = "main",
        limit: int = 10_000,
        max_queries: Optional[int] = None,
        statement_timeout_s: Optional[int] = None,
        query_tag: Optional[str] = None,
    ) -> None:
        super().__init__(
            connection_string,
            schema_name="main",
            limit=limit,
            max_queries=max_queries,
            statement_timeout_s=statement_timeout_s,
            query_tag=query_tag,
        )

    def _conn_lazy(self):
        if self._conn is None:
            from .connectors.sqlite_source import connect_read_only

            self._conn = connect_read_only(self.connection_string)
        return self._conn

    def _as_text(self, expr: str) -> str:
        return f"CAST({expr} AS TEXT)"

    def _ratio(self, numerator: str, denominator: str) -> str:
        return f"CAST({numerator} AS REAL) / NULLIF({denominator}, 0)"

    def _real(self, expr: str) -> str:
        return f"CAST({expr} AS REAL)"

    def _contains(self, value: str, needle: str) -> str:
        return f"instr({value}, {needle}) > 0"


# ── Concrete CSV value sampler ──────────────────────────────────────


#: What :class:`CsvValueSampler` reads as NULL by default: ``\N``, as written by
#: PostgreSQL's text-format ``COPY`` and Snowflake's default unload (issue #47).
#: r2g's CSV source uses the same default.
CSV_DEFAULT_NULL_VALUES: tuple[str, ...] = ("\\N",)


def _is_timeout(err: BaseException) -> bool:
    """A read abandoned by :meth:`CsvValueSampler._within_timeout`.

    ``concurrent.futures.TimeoutError`` is the built-in ``TimeoutError`` from Python
    3.11 on, but its own class on 3.10.
    """
    from concurrent.futures import TimeoutError as FuturesTimeout

    return isinstance(err, (TimeoutError, FuturesTimeout))


class CsvValueSampler(_Governed):
    """Sampler that computes FK value-overlap ratios across CSV files.

    A CSV source is a directory of files (one per table, filename stem =
    table name). For each ``(local_column, foreign_column)`` pair we read
    just those two columns (bounded by ``limit`` rows) and return the
    fraction of distinct local values that also appear in the foreign
    column — the same statistic :class:`PostgresValueSampler` computes
    with a ``LEFT JOIN``.

    Values are compared as *raw text* (columns are read with type
    inference disabled) so that ``1`` and ``1.0`` — which Polars might
    otherwise type as int on one side and float on the other — still
    match on their textual token, which is what actually joins in the
    file.

    ``null_values`` are read as NULL, not as values (issue #47). The default,
    ``\\N``, is how PostgreSQL's text-format ``COPY`` and Snowflake's default
    unload write NULL; a column of them would otherwise score as a key that
    matches nothing, and the zero-overlap veto would drop a valid foreign key.
    Pass ``()`` to keep ``\\N`` as text. ``""`` is deliberately not a default:
    Polars applies ``null_values`` whatever the quoting, so it would also null a
    quoted empty string, which PostgreSQL's CSV format writes for ``''``. Empty
    fields are already left out of every comparison (:meth:`_present`).

    The sampler is resilient: any read failure (missing file, unreadable
    column, Polars error) is logged and surfaced as ``None`` so the
    name-based score still wins. ``close`` is a no-op; the context-manager
    protocol is provided for parity with :class:`PostgresValueSampler`.

    It also discovers keys from the data (``column_stats`` / ``combo_stats``, #18), over
    the same text: a value is present when it is neither NULL nor empty, as in every
    other probe here. Governed like the SQL samplers, a read standing in for a query:
    ``max_queries`` caps the reads; past ``statement_timeout_s`` a read is abandoned and
    answers ``None`` at once (Polars cannot be interrupted, so the read itself finishes
    in the background); ``query_tag`` is on the log events. A missing directory shows
    as ``stats["connect_failed"]``.

    A file whose read timed out is not read again (#137): each new read of it would
    also time out and leave one more full read running in the background, so a large
    file under a timeout and no ``max_queries`` piled them up. Its later reads answer
    ``None`` at once, without spending the budget. A timed-out read of the first
    ``limit`` rows stops every read of the file; a timed-out read of the whole file
    stops only whole-file reads, since the first ``limit`` rows may still come back.
    """

    _log_name = "csv_sampler"
    #: ``(file, bounded)`` for each read that timed out (#137). A class-level default,
    #: like the governor's, for a sampler built without this constructor.
    _timed_out: frozenset[tuple[str, bool]] = frozenset()

    def __init__(
        self,
        connection_string: str,
        *,
        delimiter: str = ",",
        has_header: bool = True,
        limit: int = 10_000,
        null_values: Sequence[str] = CSV_DEFAULT_NULL_VALUES,
        max_queries: Optional[int] = None,
        statement_timeout_s: Optional[int] = None,
        query_tag: Optional[str] = None,
    ) -> None:
        from pathlib import Path

        self.connection_string = connection_string
        self.delimiter = delimiter
        self.has_header = has_header
        # r2g's subclass sets this attribute itself, after calling this constructor.
        self.null_values = tuple(null_values)
        self.limit = max(100, int(limit))
        self.directory = Path(connection_string).expanduser()
        self._init_governor(max_queries, statement_timeout_s, query_tag)

    def close(self) -> None:
        return None

    def __enter__(self) -> "CsvValueSampler":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _resolve(self, table: str):
        from .connectors.csv_source import resolve_csv_table_path

        return resolve_csv_table_path(self.directory, table)

    def _distinct_text_values(
        self, table: str, column: str, *, bounded: bool = True
    ) -> Optional[set[str]]:
        """Distinct, non-empty textual values for a column, or ``None`` if unreadable.

        ``bounded`` caps the read at ``limit`` rows. The *referenced* side of an overlap
        comparison must pass ``bounded=False`` (issue #10): a sample of the parent answers
        a different question, and a valid foreign key into a file longer than the bound
        would otherwise score near zero. Reading one column of one CSV in full is the
        price of a correct answer, and for a file-backed source it is a cheap one.
        """
        series = self._text_values(table, column, bounded=bounded)
        return None if series is None else set(series.to_list())

    def __call__(
        self,
        local_table: str,
        local_column: str,
        foreign_table: str,
        foreign_column: str,
    ) -> SamplerResult:
        """Return the fraction of distinct local values present in the
        foreign column, or ``None`` if either side could not be read."""
        local_vals = self._distinct_text_values(local_table, local_column)
        if not local_vals:
            return None
        foreign_vals = self._distinct_text_values(foreign_table, foreign_column, bounded=False)
        if foreign_vals is None:
            return None
        # Issue #12: a key differing only in case or padding must not read as absent.
        # Normalizing means another pass over the whole referenced column, which for a
        # file-backed source is already the expensive half, so it runs only when the
        # strict score leaves the outcome open (_STRICT_IS_CONCLUSIVE).
        exact = len(local_vals & foreign_vals) / len(local_vals)
        if _conclusive(exact):
            return Overlap(exact, normalized=False)
        local_norm = {v.strip().lower() for v in local_vals}
        foreign_norm = {v.strip().lower() for v in foreign_vals}
        norm = len(local_norm & foreign_norm) / len(local_norm) if local_norm else None
        return _better(exact, norm)

    # ── Denormalization probes (PRD Phase 11) ──────────────────────

    def _read_columns(self, table: str, columns: list[str], *, bounded: bool = True):
        """Read ``columns`` of ``table`` as raw text (type inference off), capped at
        ``limit`` rows unless ``bounded=False``; a Polars frame, or ``None`` if unreadable.

        r2g's ``CsvValueSampler`` subclass calls this too.

        A header with a doubled quote is read under its correct name (#132). A
        column asked for by the name Polars gave it before that fix, as a schema
        saved earlier or a caller with its own Polars reader would hold, is
        still found and comes back under the name it was asked for.
        """
        import polars as pl

        from .dump_reader import header_renames

        if not self.directory.is_dir():
            if self._connect_error is None:
                self._connect_error = f"no directory at {self.directory}"
                logger.warning(
                    "csv_sampler_connect_failed",
                    error=self._connect_error,
                    query_tag=self.query_tag,
                )
            return None
        path = self._resolve(table)
        if path is None:
            return None
        if (str(path), True) in self._timed_out or (
            not bounded and (str(path), False) in self._timed_out
        ):
            return None
        if self._budget_spent():
            return None
        self.queries_run += 1

        def read() -> Any:
            # Read under Polars's names and hand back the names asked for: a
            # real name, or Polars's own, which passes through unchanged.
            renames = header_renames(path, self.delimiter, self.has_header)
            to_polars = {real: name for name, real in renames.items()}
            wanted = [to_polars.get(c, c) for c in columns]
            back = {w: c for w, c in zip(wanted, columns) if w != c}
            frame = pl.read_csv(
                str(path),
                separator=self.delimiter,
                has_header=self.has_header,
                columns=wanted,
                n_rows=self.limit if bounded else None,
                infer_schema_length=0,  # read everything as Utf8 (raw text)
                null_values=list(self.null_values) or None,
            )
            return frame.rename(back) if back else frame

        try:
            frame = self._within_timeout(read)
        except Exception as err:  # noqa: BLE001
            if _is_timeout(err):
                self._timed_out = frozenset({*self._timed_out, (str(path), bounded)})
                logger.warning(
                    "csv_sampler_read_timed_out",
                    table=table,
                    rows="first limit" if bounded else "all",
                    statement_timeout_s=self.statement_timeout_s,
                    query_tag=self.query_tag,
                    hint=(
                        "later reads of this file return None"
                        if bounded
                        else "later whole-file reads of this file return None"
                    ),
                )
                return None
            logger.warning(
                "csv_sampler_read_failed",
                table=table,
                columns=columns,
                error=str(err) or type(err).__name__,
                query_tag=self.query_tag,
            )
            return None
        return frame if frame.columns else None

    def _within_timeout(self, read: Callable[[], Any]) -> Any:
        """Run ``read``, or raise ``TimeoutError`` once ``statement_timeout_s`` passes."""
        if self.statement_timeout_s is None:
            return read()
        from concurrent.futures import ThreadPoolExecutor

        pool = ThreadPoolExecutor(max_workers=1)
        try:
            return pool.submit(read).result(timeout=self.statement_timeout_s)
        finally:
            pool.shutdown(wait=False)  # an abandoned read finishes on its own

    @staticmethod
    def _present(frame: Any, columns: list[str]) -> Any:
        """Rows where every one of ``columns`` holds a value (not NULL, not empty).

        Filters the frame, not a Series: ``DataFrame.filter`` takes expressions while
        ``Series.filter`` wants a boolean mask and raises on an expression. With type
        inference off every column is text, so ``!= ""`` is a valid emptiness test.
        """
        import polars as pl

        for c in columns:
            frame = frame.filter(pl.col(c).is_not_null() & (pl.col(c) != ""))
        return frame

    def _text_values(self, table: str, column: str, *, bounded: bool = True) -> Any:
        """One column's present values as a text Series, or ``None`` if unreadable."""
        frame = self._read_columns(table, [column], bounded=bounded)
        if frame is None:
            return None
        name = frame.columns[0]
        return self._present(frame, [name]).get_column(name)

    def distinct_ratio(self, table: str, column: str) -> SamplerResult:
        series = self._text_values(table, column)
        if series is None or series.len() == 0:
            return None
        return float(series.n_unique() / series.len())

    def group_single_valued(
        self, table: str, determinant_columns: list[str], dependent_column: str
    ) -> SamplerResult:
        import polars as pl

        frame = self._read_columns(table, [*determinant_columns, dependent_column])
        if frame is None:
            return None
        frame = self._present(frame, determinant_columns)
        if frame.is_empty():
            return None
        grouped = frame.group_by(determinant_columns).agg(
            pl.col(dependent_column).n_unique().alias("dcount")
        )
        if grouped.is_empty():
            return None
        single = grouped.get_column("dcount") <= 1
        return float(single.sum() / single.len())

    def delimiter_rate(self, table: str, column: str, delimiter: str) -> SamplerResult:
        series = self._text_values(table, column)
        if series is None or series.len() == 0:
            return None
        contains = series.str.contains(delimiter, literal=True)
        return float(contains.sum() / series.len())

    # ── Key discovery (KeyProbe, #18) ──────────────────────────────

    def column_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[dict[str, tuple[int, int, int]]]:
        """``{column: (rows, present, distinct present)}``: the first ``limit`` rows when
        ``sample``, the whole file otherwise, in one read."""
        if not columns:
            return {}
        frame = self._read_columns(table, list(columns), bounded=sample)
        if frame is None:
            return None
        rows = frame.height
        out: dict[str, tuple[int, int, int]] = {}
        for c in columns:
            present = self._present(frame.select(c), [c]).get_column(c)
            out[c] = (rows, present.len(), present.n_unique())
        return out

    def combo_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> Optional[tuple[int, int, int]]:
        """``(rows, rows with every column present, distinct such tuples)``."""
        if not columns:
            return None
        frame = self._read_columns(table, list(columns), bounded=sample)
        if frame is None:
            return None
        present = self._present(frame, list(columns))
        return frame.height, present.height, present.unique().height


# ── Concrete Snowflake value sampler (cost-governed) ──────────────────


class SnowflakeValueSampler:
    """FK value-overlap sampler for Snowflake, with a cost governor.

    Every query consumes warehouse credits, so -- following the BigQuery design
    (``docs/DESIGN-ADDENDUM-bigquery.md`` D3) -- probing is bounded three ways,
    none of them unbounded by default:

    - **Query budget.** At most ``max_queries`` probe queries per sampler. On
      exhaustion every probe returns ``None`` (the protocol's "not evaluated"),
      so inference falls back to names instead of failing or spending more.
    - **Statement timeout.** ``STATEMENT_TIMEOUT_IN_SECONDS`` is set on the
      session, so a probe that turns out expensive is cancelled by Snowflake.
    - **Per-column cache.** The protocol is called once per candidate *pair*;
      each column's bounded distinct set is fetched once and reused, turning
      O(pairs) scans into O(columns).

    Probes carry ``QUERY_TAG`` (default ``rsa-value-sampler``) so their cost is
    findable in ``QUERY_HISTORY``. ``stats`` reports what was spent.

    **Overlap is measured against the whole foreign column**, not a prefix of
    it. The local side is a bounded distinct sample; when the foreign column's
    distinct values fit the bound they are compared client-side, otherwise the
    sampled local values are checked server-side against the full column.
    (Comparing against an arbitrary ``LIMIT``-ed slice of a large foreign table
    scores a valid FK near zero.) Values are compared as text that Snowflake
    renders with ``TO_VARCHAR`` on both sides, so the client-side and server-side
    paths agree for every column type.

    Pass ``connection_string`` (password, key-pair or ``authenticator`` URL) or an
    open ``connection``. A supplied connection is used as-is: its session
    settings are never changed and it is not closed. Every probe carries a
    per-query ``timeout``, so the time limit holds on either kind of connection
    even when session settings cannot be applied. A failed connection is tried
    once per sampler, never once per probe.
    """

    def __init__(
        self,
        connection_string: str | None = None,
        *,
        connection: Any = None,
        schema_name: str = "PUBLIC",
        limit: int = 10_000,
        max_queries: int = 200,
        statement_timeout_s: int = 60,
        query_tag: str = "rsa-value-sampler",
    ) -> None:
        if connection is None and not connection_string:
            raise ValueError("SnowflakeValueSampler needs a connection_string or a connection")
        if int(max_queries) < 1:
            raise ValueError("max_queries must be at least 1: sampling has no unbounded mode")
        if int(statement_timeout_s) < 1:
            raise ValueError("statement_timeout_s must be at least 1 second")
        self.connection_string = connection_string
        self.limit = max(100, int(limit))
        self.max_queries = int(max_queries)
        self.statement_timeout_s = int(statement_timeout_s)
        self.query_tag = query_tag
        self._conn = connection
        self._owns_conn = connection is None
        self._session_ready = False
        self._connect_error: str | None = None
        self._connect_params: dict[str, Any] = {}
        self.schema_name = schema_name.upper() if schema_name else "PUBLIC"
        if connection_string:
            from .connectors.snowflake import _parse_snowflake_url

            self._connect_params = _parse_snowflake_url(connection_string)
            url_schema = self._connect_params.pop("_url_schema", None)
            if url_schema and schema_name in (None, "", "public", "PUBLIC"):
                self.schema_name = url_schema.upper()
        # A column whose fetch failed is cached as None, so it is not re-queried
        # (and re-charged to the budget) for every candidate pair touching it.
        self._distinct_cache: dict[tuple[str, str], tuple[frozenset[str], bool] | None] = {}
        self.queries_run = 0
        self.cache_hits = 0
        self.budget_exhausted = False

    # ── lifecycle ──

    def close(self) -> None:
        if self._conn is not None and self._owns_conn:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
        if self._owns_conn:
            self._conn = None
            self._session_ready = False

    def __enter__(self) -> "SnowflakeValueSampler":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def stats(self) -> dict[str, Any]:
        """What the governor allowed: queries run, cache hits, whether it stopped."""
        return {
            "queries_run": self.queries_run,
            "max_queries": self.max_queries,
            "cache_hits": self.cache_hits,
            "budget_exhausted": self.budget_exhausted,
            "connect_failed": self._connect_error is not None,
        }

    def _conn_lazy(self) -> Any:
        if self._conn is None:
            from .connectors.snowflake import _load_snowflake_connector

            params = dict(self._connect_params)
            params.setdefault("schema", self.schema_name)
            snowflake = _load_snowflake_connector()
            try:
                self._conn = snowflake.connect(**params)
            except Exception as err:
                # ``from None``: the driver's original error can echo the password
                # or key path, and a chained __cause__ is printed by any traceback.
                raise connection_error(
                    "Failed to connect to Snowflake", err, secrets_in(params)
                ) from None
        if self._owns_conn and not self._session_ready:
            self._session_ready = True
            # Session settings are metadata statements (no warehouse), so they are
            # not charged to the probe budget. Only applied to a connection the
            # sampler opened: a caller's session is never altered. Best-effort --
            # the per-query ``timeout`` in :meth:`_run` bounds every probe even
            # if these fail -- but a failure is a warning, not a footnote.
            for stmt in (
                f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {self.statement_timeout_s}",
                "ALTER SESSION SET QUERY_TAG = '" + self.query_tag.replace("'", "''") + "'",
            ):
                try:
                    cur = self._conn.cursor()
                    try:
                        cur.execute(stmt)
                    finally:
                        cur.close()
                except Exception as err:  # noqa: BLE001
                    logger.warning("snowflake_sampler_session_setting_skipped", error=_masked(self, err))
        return self._conn

    # ── governed execution ──

    def _run(self, sql: str, params: tuple) -> list[tuple] | None:
        """Execute one probe within budget; ``None`` on exhaustion or any failure."""
        if self.queries_run >= self.max_queries:
            if not self.budget_exhausted:
                self.budget_exhausted = True
                logger.warning(
                    "snowflake_sampler_budget_exhausted",
                    max_queries=self.max_queries,
                    hint="remaining probes return None; inference falls back to names",
                )
            return None
        if self._connect_error is not None:
            return None
        try:
            conn = self._conn_lazy()
        except Exception as err:  # noqa: BLE001
            # One attempt per sampler: retrying per probe turns a bad credential
            # into hundreds of failed logins, enough to lock the service user out.
            self._connect_error = _masked(self, err)
            logger.warning(
                "fk_sampler_connect_failed",
                error=self._connect_error,
                hint="remaining probes return None without reconnecting",
            )
            return None
        self.queries_run += 1
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params, timeout=self.statement_timeout_s)
                return list(cur.fetchall())
            finally:
                cur.close()
        except Exception as err:  # noqa: BLE001
            logger.warning("snowflake_sampler_query_failed", error=_masked(self, err))
            return None

    _ident = staticmethod(quote_ansi)

    def _table(self, table: str) -> str:
        return f"{self._ident(self.schema_name)}.{self._ident(table)}"

    def _distinct(self, table: str, column: str) -> tuple[frozenset[str], bool] | None:
        """Bounded distinct non-null values of a column, cached; flag = complete set.

        Values come back as Snowflake's ``TO_VARCHAR`` text -- the same rendering
        the server-side membership test uses -- so timestamps, booleans and large
        floats compare equal on both paths. (Rendering them in Python instead
        gives ``True`` vs ``true`` and ``10000000000000000`` vs ``1e+16``.)
        """
        key = (table, column)
        if key in self._distinct_cache:
            self.cache_hits += 1
            return self._distinct_cache[key]
        col = self._ident(column)
        rows = self._run(
            f"SELECT DISTINCT TO_VARCHAR({col}) FROM {self._table(table)} WHERE {col} IS NOT NULL LIMIT %s",  # noqa: S608 - quoted identifiers from the catalog
            (self.limit + 1,),
        )
        if rows is None:
            if not self.budget_exhausted and self._connect_error is None:
                self._distinct_cache[key] = None  # the query itself failed
            return None
        values = [r[0] for r in rows]
        result = (frozenset(values[: self.limit]), len(values) <= self.limit)
        self._distinct_cache[key] = result
        return result

    # ── sampler protocol ──

    def __call__(
        self,
        local_table: str,
        local_column: str,
        foreign_table: str,
        foreign_column: str,
    ) -> SamplerResult:
        """Fraction of sampled distinct local values present in the foreign column."""
        local = self._distinct(local_table, local_column)
        if local is None or not local[0]:
            return None
        local_values = local[0]
        foreign = self._distinct(foreign_table, foreign_column)
        if foreign is None:
            return None
        foreign_values, complete = foreign
        # Issue #12: a key differing only in case or padding must not read as absent.
        local_norm = {v.strip().lower() for v in local_values}
        if complete:
            exact = len(local_values & foreign_values) / len(local_values)
            if _conclusive(exact):
                return Overlap(exact, normalized=False)
            foreign_norm = {v.strip().lower() for v in foreign_values}
            return _better(
                exact,
                len(local_norm & foreign_norm) / len(local_norm) if local_norm else None,
            )
        # The foreign column has more distinct values than the bound: test the
        # sampled local values against the whole column, server-side.
        #
        # Unlike the other samplers this keeps *both* comparisons in one statement
        # rather than running the normalized one conditionally. Here the scarce
        # resource is the query budget, not wall-clock: splitting it would cost a
        # second query on exactly the weak pairs issue #12 is about, and the budget is
        # a hard cap that decides how many pairs get evaluated at all. One scan
        # computing two conditional counts is the cheaper trade on this path.
        import json

        fcol = self._ident(foreign_column)
        flatten = "(SELECT VALUE::STRING FROM TABLE(FLATTEN(INPUT => PARSE_JSON(%s))))"
        rows = self._run(
            "SELECT "
            f"COUNT(DISTINCT CASE WHEN TO_VARCHAR({fcol}) IN {flatten} "
            f"THEN TO_VARCHAR({fcol}) END), "
            f"COUNT(DISTINCT CASE WHEN LOWER(TRIM(TO_VARCHAR({fcol}))) IN {flatten} "
            f"THEN LOWER(TRIM(TO_VARCHAR({fcol}))) END) "
            f"FROM {self._table(foreign_table)}",  # noqa: S608
            (json.dumps(sorted(local_values)), json.dumps(sorted(local_norm))),
        )
        if not rows:
            return None
        remote_exact = (
            None if rows[0][0] is None else min(1.0, float(rows[0][0]) / len(local_values))
        )
        remote_norm = (
            None
            if rows[0][1] is None or not local_norm
            else min(1.0, float(rows[0][1]) / len(local_norm))
        )
        return _better(remote_exact, remote_norm)

    # ── Denormalization probes (PRD Phase 11) ──

    def _scalar(self, sql: str, params: tuple) -> SamplerResult:
        rows = self._run(sql, params)
        if not rows or rows[0][0] is None:
            return None
        return float(rows[0][0])

    def distinct_ratio(self, table: str, column: str) -> SamplerResult:
        col = self._ident(column)
        return self._scalar(
            f"WITH s AS (SELECT {col} AS v FROM {self._table(table)} "  # noqa: S608
            f"WHERE {col} IS NOT NULL LIMIT %s) "
            "SELECT COUNT(DISTINCT v) / NULLIF(COUNT(*), 0) FROM s",
            (self.limit,),
        )

    def group_single_valued(
        self, table: str, determinant_columns: list[str], dependent_column: str
    ) -> SamplerResult:
        det = ", ".join(self._ident(c) for c in determinant_columns)
        not_null = " AND ".join(f"{self._ident(c)} IS NOT NULL" for c in determinant_columns)
        return self._scalar(
            f"WITH s AS (SELECT {det}, {self._ident(dependent_column)} AS dep "  # noqa: S608
            f"FROM {self._table(table)} LIMIT %s), "
            f"g AS (SELECT {det}, COUNT(DISTINCT dep) AS dcount FROM s WHERE {not_null} GROUP BY {det}) "
            "SELECT AVG(IFF(dcount <= 1, 1.0, 0.0)) FROM g",
            (self.limit,),
        )

    def delimiter_rate(self, table: str, column: str, delimiter: str) -> SamplerResult:
        col = self._ident(column)
        return self._scalar(
            f"WITH s AS (SELECT TO_VARCHAR({col}) AS v FROM {self._table(table)} "  # noqa: S608
            f"WHERE {col} IS NOT NULL LIMIT %s) "
            "SELECT AVG(IFF(CONTAINS(v, %s), 1.0, 0.0)) FROM s",
            (self.limit, delimiter),
        )

    # ── Key profiling probes (key_profiling.KeyProbe) ──

    def column_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> dict[str, tuple[int, int, int]] | None:
        """``{column: (rows, non_null, distinct)}`` in one governed query.

        ``sample=True`` reads the first ``limit`` rows -- enough to *reject* a
        column (any duplicate or NULL is conclusive); ``sample=False`` counts the
        whole table, to *confirm* the survivors.
        """
        if not columns:
            return {}
        cols = [self._ident(c) for c in columns]
        source = f"{self._table(table)}"
        params: tuple = ()
        if sample:
            source = f"(SELECT {', '.join(cols)} FROM {self._table(table)} LIMIT %s)"
            params = (self.limit,)
        parts = ["COUNT(*)"] + [f"COUNT({c}), COUNT(DISTINCT {c})" for c in cols]
        rows = self._run(f"SELECT {', '.join(parts)} FROM {source}", params)  # noqa: S608
        if not rows:
            return None
        r = rows[0]
        total = int(r[0])
        return {
            name: (total, int(r[1 + 2 * i]), int(r[2 + 2 * i])) for i, name in enumerate(columns)
        }

    def combo_stats(
        self, table: str, columns: Sequence[str], *, sample: bool
    ) -> tuple[int, int, int] | None:
        """``(rows, rows with every column non-null, distinct non-null tuples)``."""
        cols = [self._ident(c) for c in columns]
        not_null = " AND ".join(f"{c} IS NOT NULL" for c in cols)
        limit = " LIMIT %s" if sample else ""
        params: tuple = (self.limit,) if sample else ()
        rows = self._run(
            f"WITH s AS (SELECT {', '.join(cols)} FROM {self._table(table)}{limit}) "  # noqa: S608
            f"SELECT (SELECT COUNT(*) FROM s), "
            f"(SELECT COUNT(*) FROM s WHERE {not_null}), "
            f"(SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(cols)} FROM s WHERE {not_null}))",
            params,
        )
        if not rows:
            return None
        return int(rows[0][0]), int(rows[0][1]), int(rows[0][2])


def create_value_sampler(
    source_type: str | None,
    connection_string: str,
    *,
    pg_schema: str = "public",
    source_params: dict | None = None,
    limit: int = 10_000,
    max_queries: int | None = None,
    statement_timeout_s: int | None = None,
    query_tag: str | None = None,
):
    """Build a value-overlap sampler for a source, or ``None`` if unsupported.

    ``max_queries`` / ``statement_timeout_s`` / ``query_tag`` govern every sampler,
    and every sampler implements key profiling (``column_stats`` / ``combo_stats``,
    #18). Left as ``None`` they keep each sampler's own default: ungoverned, as they
    always were, except Snowflake, governed by its built-in budget and timeout.

    PostgreSQL (incl. ``postgres`` / ``pg`` aliases) → :class:`PostgresValueSampler`,
    MySQL / MariaDB → :class:`MySQLValueSampler`, SQL Server →
    :class:`SQLServerValueSampler`, DuckDB → :class:`DuckDbValueSampler`, SQLite →
    :class:`SqliteValueSampler`, Databricks → :class:`DatabricksValueSampler`,
    Snowflake → :class:`SnowflakeValueSampler` (cost-governed),
    CSV → :class:`CsvValueSampler`; any other type returns ``None`` (the caller
    should fall back to name-only inference). Connector / import errors are
    allowed to propagate so callers can decide whether to log-and-continue.
    """
    from .connectors.base import expand_env_vars, normalize_source_type

    key = normalize_source_type(source_type)
    params = source_params or {}
    # Resolve $VAR credential references the same way create_source_connector does.
    connection_string = expand_env_vars(connection_string)
    governance: dict[str, Any] = {
        k: v
        for k, v in (
            ("max_queries", max_queries),
            ("statement_timeout_s", statement_timeout_s),
            ("query_tag", query_tag),
        )
        if v is not None
    }
    if key == "postgresql":
        return PostgresValueSampler(
            connection_string, schema_name=pg_schema, limit=limit, **governance
        )
    if key == "mysql":
        return MySQLValueSampler(
            connection_string, schema_name=pg_schema, limit=limit, **governance
        )
    if key == "sqlserver":
        return SQLServerValueSampler(
            connection_string, schema_name=pg_schema, limit=limit, **governance
        )
    if key == "duckdb":
        return DuckDbValueSampler(
            connection_string, schema_name=pg_schema, limit=limit, **governance
        )
    if key == "sqlite":
        return SqliteValueSampler(connection_string, limit=limit, **governance)
    if key == "databricks":
        return DatabricksValueSampler(
            connection_string, schema_name=pg_schema, limit=limit, **governance
        )
    if key == "snowflake":
        # Governed by default (query budget + statement timeout); see the class.
        return SnowflakeValueSampler(
            connection_string, schema_name=pg_schema, limit=limit, **governance
        )
    if key == "csv":
        null_values = params.get("null_values", CSV_DEFAULT_NULL_VALUES)
        return CsvValueSampler(
            connection_string,
            delimiter=params.get("delimiter", ","),
            has_header=bool(params.get("has_header", True)),
            limit=limit,
            null_values=(null_values,) if isinstance(null_values, str) else tuple(null_values),
            **governance,
        )
    return None
