"""Run the corpus measurement (#27) against live databases, and compare it with a baseline.

``corpus_eval`` is the scorer; this module is the run. It reads Chinook, Northwind and
Pagila from one Postgres server, strips what each declares, and scores what inference
and key profiling find again. The result is written as JSON, so a change to inference
can be judged by the keys it gained and lost, not only by two numbers moving.

The three databases are the ones r2g's ``docker-compose.yml`` loads (its ``docker/``
folder holds the dumps, Pagila's data included). Any Postgres holding them works::

    python -m tests.corpus_run --pg-dsn postgresql://r2g:r2g_test_2026@localhost:5432 \\
        --json /path/to/now.json --compare tests/fixtures/corpus_baseline.json

``--compare`` prints what moved against an earlier run and exits 1 if anything did, so
an inference change cannot shift the corpus without someone seeing which keys moved.
After a deliberate change, write the new run over the baseline and commit both.

The three databases name their keys tidily, so name rules alone get almost everything
right and the corpus cannot show whether the score separates right from wrong.
``--sqlite DIR`` adds every ``*.sqlite`` file under ``DIR`` (one level of folders
deep): the BIRD benchmark's dev databases, for one, have real wrong proposals to
separate. BIRD is CC BY-SA, so neither its files nor a run over them go in this
repository; keep that baseline beside the files. ``--undeclared FILE`` adds keys a
database should declare and does not, as ``{"corpus": ["t(c) -> ft(fc)", ...]}``.
Primary keys are measured on Postgres only: key profiling does not run on SQLite yet
(#18).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

from relational_schema_analyzer.connectors.base import create_connector
from relational_schema_analyzer.fk_inference import InferenceOptions, create_value_sampler
from relational_schema_analyzer.key_profiling import profile_primary_keys

from tests.corpus_eval import (
    Ref,
    Score,
    score_fk_inference,
    score_primary_keys,
    total,
    without_any_keys,
)

CORPORA = ("chinook", "northwind", "pagila")

#: Keys a dump should declare and does not, each checked by hand. Pagila's schema dump
#: declares the three foreign keys of partitions ``payment_p2022_01`` to ``_06`` and
#: none of ``payment_p2022_07``'s, though its columns and data are the same: every
#: ``customer_id``, ``staff_id`` and ``rental_id`` in it exists in its target.
UNDECLARED: dict[str, list[str]] = {
    "pagila": [
        "payment_p2022_07(customer_id) -> customer(customer_id)",
        "payment_p2022_07(rental_id) -> rental(rental_id)",
        "payment_p2022_07(staff_id) -> staff(staff_id)",
        # The dump declares `store`'s address key but not its manager's; every one of the
        # 500 `manager_staff_id` values is a `staff_id`.
        "store(manager_staff_id) -> staff(staff_id)",
    ],
}

#: The measurements. ``names`` is what ``analyze`` does by default: name rules only.
#: ``sampled`` adds value overlap, as r2g, direct callers and ``analyze
#: --sample-overlap`` run it. ``searched`` adds the value search for keys no name points
#: at (#80, ``search_by_values``). ``keys`` strips every key and asks key profiling to
#: find the primary keys again.
MEASURES = ("names", "sampled", "searched", "keys")


def _dsn(base: str, database: str) -> str:
    return base.rstrip("/") + "/" + database


def _parse_ref(text: str) -> Ref:
    """``"t(a,b) -> ft(x,y)"``, the form :func:`_items` writes, back into a :data:`Ref`."""
    left, right = (side.strip() for side in text.split("->"))

    def split(side: str) -> tuple[str, tuple[str, ...]]:
        name, _, cols = side.partition("(")
        return name.strip().lower(), tuple(c.strip().lower() for c in cols.rstrip(")").split(","))

    (t, cols), (ft, fcols) = split(left), split(right)
    return (t, cols, ft, fcols)


def sources(
    pg_dsn: Optional[str], sqlite_dir: Optional[Path]
) -> list[tuple[str, str, str]]:
    """``(corpus, connector kind, DSN or path)`` for every database to measure."""
    out = [(name, "postgresql", _dsn(pg_dsn, name)) for name in CORPORA] if pg_dsn else []
    if sqlite_dir is not None:
        files = sorted({*sqlite_dir.glob("*.sqlite"), *sqlite_dir.glob("*/*.sqlite")})
        out += [(f.stem, "sqlite", str(f)) for f in files]
    return out


def _items(items: set) -> list[str]:
    """A score's key sets as sorted, readable strings, stable across runs."""
    out = []
    for item in items:
        if len(item) == 4:
            t, cols, ft, fcols = item
            out.append(f"{t}({','.join(cols)}) -> {ft}({','.join(fcols)})")
        else:
            t, cols = item
            out.append(f"{t}({','.join(cols)})")
    return sorted(out)


def _as_dict(score: Score) -> dict[str, Any]:
    return {
        "expected": score.expected,
        "proposed": score.proposed,
        "correct": score.correct,
        "precision": score.precision,
        "recall": score.recall,
        "missed": _items(score.missed),
        "spurious": _items(score.spurious),
        "declined": dict(sorted(score.declined.items())),
        "unchecked": _items(score.unchecked),
        "by_score": _by_score(score),
    }


def _by_score(score: Score) -> dict[str, dict[str, int]]:
    """How many right and wrong proposals sit at each confidence (#27 step 3).

    A score that separates right from wrong puts them at different values; one that
    does not puts both on the same value, whatever its precision.
    """
    out: dict[str, dict[str, int]] = {"right": {}, "wrong": {}}
    for item, conf in score.scores.items():
        side = out["wrong" if item in score.spurious else "right"]
        side[f"{conf:.2f}"] = side.get(f"{conf:.2f}", 0) + 1
    return {k: dict(sorted(v.items())) for k, v in out.items()}


def _pooled_by_score(per_corpus: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {"right": {}, "wrong": {}}
    for s in per_corpus:
        for side, counts in s.get("by_score", {}).items():
            for conf, n in counts.items():
                out[side][conf] = out[side].get(conf, 0) + n
    return {k: dict(sorted(v.items())) for k, v in out.items()}


def measure(
    srcs: list[tuple[str, str, str]],
    undeclared: Optional[dict[str, list[str]]] = None,
) -> dict[str, dict[str, Any]]:
    """Score every measure on every source; ``{measure: {corpus: score dict}}``."""
    extra = {**UNDECLARED, **(undeclared or {})}
    scores: dict[str, list[Score]] = {m: [] for m in MEASURES}
    for name, kind, dsn in srcs:
        schema = create_connector(kind, dsn).get_schema()
        sampler = create_value_sampler(kind, dsn)
        known = [_parse_ref(r) for r in extra.get(name, [])]
        try:
            scores["names"].append(score_fk_inference(schema, corpus=name, undeclared=known))
            scores["sampled"].append(
                score_fk_inference(
                    schema,
                    corpus=name,
                    options=InferenceOptions(sample_overlap=True),
                    sampler=sampler,
                    undeclared=known,
                )
            )
            scores["searched"].append(
                score_fk_inference(
                    schema,
                    corpus=name,
                    options=InferenceOptions(sample_overlap=True, search_by_values=True),
                    sampler=sampler,
                    undeclared=known,
                )
            )
            if callable(getattr(sampler, "combo_stats", None)):  # can profile keys (#18)
                profile = profile_primary_keys(without_any_keys(schema), sampler)
                scores["keys"].append(score_primary_keys(schema, profile, corpus=name))
        finally:
            close = getattr(sampler, "close", None)
            if close:
                close()
    out: dict[str, dict[str, Any]] = {}
    for m, per_corpus in scores.items():
        if not per_corpus:
            continue
        out[m] = {s.corpus: _as_dict(s) for s in per_corpus}
        pooled = _as_dict(total(per_corpus))
        pooled["by_score"] = _pooled_by_score(list(out[m].values()))
        out[m]["ALL"] = pooled
    return out


def _fmt(v: Optional[float]) -> str:
    return "  n/a" if v is None else f"{v:.3f}"


def report(result: dict[str, dict[str, Any]]) -> str:
    lines = []
    for m in MEASURES:
        if m not in result:
            continue
        lines.append(f"[{m}]")
        for corpus, s in result[m].items():
            declined = f" declined={len(s['declined']):3}" if s["declined"] else ""
            unchecked = f" unchecked={len(s['unchecked'])}" if s.get("unchecked") else ""
            lines.append(
                f"  {corpus:24} expected={s['expected']:3} proposed={s['proposed']:3} "
                f"correct={s['correct']:3}{declined}{unchecked}  "
                f"precision={_fmt(s['precision'])} recall={_fmt(s['recall'])}"
            )
        by_score = result[m]["ALL"].get("by_score")
        if by_score and any(by_score.values()):
            for side in ("right", "wrong"):
                counts = ", ".join(f"{c}: {n}" for c, n in by_score[side].items()) or "none"
                lines.append(f"  {side:5} by score  {counts}")
    return "\n".join(lines)


def compare(before: dict[str, dict[str, Any]], now: dict[str, dict[str, Any]]) -> list[str]:
    """What moved between two runs: keys found or lost, and wrong proposals added or gone."""
    moved = []
    for m in MEASURES:
        for corpus in sorted((set(before.get(m, {})) | set(now.get(m, {}))) - {"ALL"}):
            b, n = before.get(m, {}).get(corpus, {}), now.get(m, {}).get(corpus, {})
            for field, gained, lost in (
                ("missed", "now missed", "now found"),
                ("spurious", "new wrong proposal", "wrong proposal gone"),
                ("declined", "now declined", "no longer declined"),
                ("unchecked", "new proposal from a view", "proposal from a view gone"),
            ):
                bs, ns = set(b.get(field, [])), set(n.get(field, []))
                moved += [f"[{m}] {corpus}: {gained}: {x}" for x in sorted(ns - bs)]
                moved += [f"[{m}] {corpus}: {lost}: {x}" for x in sorted(bs - ns)]
    return moved


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--pg-dsn", help="Postgres server holding the three corpora, no database name")
    ap.add_argument("--sqlite", type=Path, help="a folder of *.sqlite files to measure as well")
    ap.add_argument("--undeclared", type=Path, help="JSON: keys each corpus should declare")
    ap.add_argument("--json", type=Path, help="write this run's result here")
    ap.add_argument("--compare", type=Path, help="an earlier run to compare against")
    args = ap.parse_args(argv)
    srcs = sources(args.pg_dsn, args.sqlite)
    if not srcs:
        ap.error("nothing to measure: give --pg-dsn, --sqlite, or both")

    undeclared = json.loads(args.undeclared.read_text()) if args.undeclared else None
    result = measure(srcs, undeclared)
    print(report(result))
    if args.json:
        args.json.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    if args.compare:
        moved = compare(json.loads(args.compare.read_text()), result)
        print("\nAgainst", args.compare, ":", "no change" if not moved else "")
        for line in moved:
            print("  " + line)
        return 1 if moved else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
