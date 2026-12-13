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
    Score,
    score_fk_inference,
    score_primary_keys,
    total,
    without_any_keys,
)

CORPORA = ("chinook", "northwind", "pagila")

#: The three measurements. ``names`` is what ``analyze`` does today (#42): name rules
#: only. ``sampled`` adds value overlap, as r2g and direct callers run it. ``keys`` strips
#: every key and asks key profiling to find the primary keys again.
MEASURES = ("names", "sampled", "keys")


def _dsn(base: str, database: str) -> str:
    return base.rstrip("/") + "/" + database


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
    }


def measure(pg_dsn: str, corpora: tuple[str, ...] = CORPORA) -> dict[str, dict[str, Any]]:
    """Score every measure on every corpus; ``{measure: {corpus: score dict}}``."""
    scores: dict[str, list[Score]] = {m: [] for m in MEASURES}
    for name in corpora:
        dsn = _dsn(pg_dsn, name)
        schema = create_connector("postgresql", dsn).get_schema()
        sampler = create_value_sampler("postgresql", dsn)
        try:
            scores["names"].append(score_fk_inference(schema, corpus=name))
            scores["sampled"].append(
                score_fk_inference(
                    schema,
                    corpus=name,
                    options=InferenceOptions(sample_overlap=True),
                    sampler=sampler,
                )
            )
            profile = profile_primary_keys(without_any_keys(schema), sampler)
            scores["keys"].append(score_primary_keys(schema, profile, corpus=name))
        finally:
            close = getattr(sampler, "close", None)
            if close:
                close()
    out: dict[str, dict[str, Any]] = {}
    for m, per_corpus in scores.items():
        out[m] = {s.corpus: _as_dict(s) for s in per_corpus}
        out[m]["ALL"] = _as_dict(total(per_corpus))
    return out


def _fmt(v: Optional[float]) -> str:
    return "  n/a" if v is None else f"{v:.3f}"


def report(result: dict[str, dict[str, Any]]) -> str:
    lines = []
    for m in MEASURES:
        lines.append(f"[{m}]")
        for corpus, s in result[m].items():
            declined = f" declined={len(s['declined']):3}" if s["declined"] else ""
            lines.append(
                f"  {corpus:10} expected={s['expected']:3} proposed={s['proposed']:3} "
                f"correct={s['correct']:3}{declined}  precision={_fmt(s['precision'])} "
                f"recall={_fmt(s['recall'])}"
            )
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
            ):
                bs, ns = set(b.get(field, [])), set(n.get(field, []))
                moved += [f"[{m}] {corpus}: {gained}: {x}" for x in sorted(ns - bs)]
                moved += [f"[{m}] {corpus}: {lost}: {x}" for x in sorted(bs - ns)]
    return moved


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--pg-dsn", required=True, help="server DSN without a database name")
    ap.add_argument("--json", type=Path, help="write this run's result here")
    ap.add_argument("--compare", type=Path, help="an earlier run to compare against")
    args = ap.parse_args(argv)

    result = measure(args.pg_dsn)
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
