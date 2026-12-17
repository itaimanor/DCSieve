#!/usr/bin/env python3
"""Filter a ranked DC set by score and optional SMT implication."""
from __future__ import annotations

import argparse
import csv
import json
import math
import platform
import sys
import time
from pathlib import Path
from dataclasses import replace

from . import filter_core as core
from . import __version__

VERSION = __version__
ADDED_FIELDS = ["filter_score_column", "filter_score_value", "threshold_used",
                "filter_status", "filter_reason", "filter_rank", "implied_by_source_dc_ids",
                "implied_by_constraints", "implication_group_size", "implication_tests",
                "implication_unknown", "smt_solver_seconds", "smt_worker_prepare_seconds",
                "smt_worker_cleanup_seconds", "smt_dispatch_seconds", "smt_future_wait_seconds",
                "smt_scheduling_measured_seconds", "smt_checks_executed"]


def add_filter_args(p, *, common=True):
    p.add_argument("--score-column", nargs="+", default=["combined_score"],
                   help="One or more score columns, separated by spaces and/or commas")
    p.add_argument("--filtering-type", choices=("combined", "gap", "individual", "none"), default="gap")
    p.add_argument("--threshold", type=float, default=0.5)
    p.add_argument("--individual-threshold", nargs="+", default=None,
                   help='e.g. "PC:0.2,SR:0.2,confidence:0.5"')
    p.add_argument("--h", type=int, default=2, help="Max SMT premise group; 0 disables SMT")
    p.add_argument("--smt-timeout-ms", type=int, default=100_000,
                   help="Per-SMT-call timeout, 0 for unlimited; unknown keeps DC")
    p.add_argument("--group-strategy", choices=("maximal", "all"), default="maximal")
    p.add_argument("--column-types", nargs="+", default=None,
                   help="Optional schema column:type (real/int/string/bool)")
    if common:
        p.add_argument("--ranking", type=Path, required=True)
        p.add_argument("--workers", type=int, default=1)
        p.add_argument("--workers-type", choices=("threading", "multiprocessing"), default="threading")
        p.add_argument("--order-mode", choices=("auto", "numeric", "string"), default="auto",
                       help="SMT ordering: reuse ranking metadata if available; otherwise numeric. SMT equality uses the selected sort.")
        p.add_argument("--out", type=Path, default=None, help="Output DIRECTORY")
        p.add_argument("--override", action="store_true")
        p.add_argument("-v", "--verbose", action="count", default=0)


def build_parser(prog=None):
    p = argparse.ArgumentParser(prog=prog, description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    add_filter_args(p)
    return p


def validate(a):
    if not a.ranking.is_file():
        raise ValueError("--ranking must point to one existing ranked CSV")
    if a.workers < 1 or a.h < 0 or a.smt_timeout_ms < 0:
        raise ValueError("workers >=1, h >=0 and SMT timeout >=0 are required")
    if not math.isfinite(a.threshold) or not 0 <= a.threshold <= 1:
        raise ValueError("--threshold must be in [0,1]")
    if a.filtering_type == "individual" and not a.individual_threshold:
        raise ValueError("--individual-threshold is required for individual mode")
    if a.filtering_type != "individual" and a.individual_threshold:
        raise ValueError("--individual-threshold can only be used with individual mode")


def _write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _write_txt(path, rows):
    with path.open("w", encoding="utf-8") as stream:
        for r in rows:
            stream.write(r["constraint"].strip() + "\n")


def _ranking_settings(path):
    """Read the metadata of a ranking created by this package, if present."""
    settings_path = path.with_name("run_settings.json")
    if path.name not in ("ranked.csv", "ranked_detailed.csv") or not settings_path.is_file():
        return {}
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    return settings if "combined_score_definition" in settings else {}


def _smt_schema(dcs, a, settings):
    mapping = settings.get("column_map", {})

    def resolve(operand):
        if operand.kind == "column":
            return replace(operand, column=mapping.get(operand.column, operand.column))
        return operand

    dcs = [replace(dc, predicates=tuple(
        replace(pred, left=resolve(pred.left), right=resolve(pred.right))
        for pred in dc.predicates)) for dc in dcs]
    overrides = {}
    for column, kind in core.parse_column_types(a.column_types).items():
        column = mapping.get(column, column)
        if column in overrides and overrides[column] != kind:
            raise ValueError(f"Conflicting column type for {column!r}")
        overrides[column] = kind
    mode = a.order_mode
    if mode == "auto":
        mode = settings.get("order_mode", "numeric")
        if mode == "auto":
            mode = "numeric"
            for column, inferred in settings.get("effective_ordering_modes", {}).items():
                if inferred == "string":
                    if column in overrides and overrides[column] != "string":
                        raise ValueError(f"Ranking requires string sort for {column!r}")
                    overrides[column] = "string"
    return dcs, core.ColumnTypes(dcs, overrides, mode).kinds


def run_filter(a, output_dir: Path | None = None):
    validate(a)
    core.configure_logging(a.verbose)
    start = time.perf_counter()
    output = Path(output_dir or a.out or a.ranking.with_name(a.ranking.stem + "_filtered"))
    if output.exists() and not output.is_dir():
        raise ValueError("--out must be a directory")
    t_read = time.perf_counter()
    headings, raw_rows = core.read_rankings(a.ranking)
    rank_settings = _ranking_settings(a.ranking)
    requested = core.parse_list(a.score_column)
    # Resolve legacy Q4 aliases only for rankings with known Q4 provenance.
    if core.GEO4 not in headings and rank_settings.get("combined_score_definition") == "Q4_weighted_geometric":
        requested = ["combined_score" if core.SCORE_ALIASES.get(c.casefold(), c) == core.GEO4 else c for c in requested]
    score_cols = core.resolve_score_columns(requested, headings)
    thresholds = core.parse_thresholds(a.individual_threshold)
    for name in thresholds:
        if name not in headings:
            raise ValueError(f"Column {name!r} required for individual threshold is missing")
    required = set(score_cols) | set(thresholds)
    records = []
    for i, row in enumerate(raw_rows):
        vals = {name: core.require_float(row, name, i + 2) for name in required}
        records.append({"_raw": row, "_source_pos": i, "_scores": vals})
    t_parsed = time.perf_counter()

    # Make all output path collision checks BEFORE loading the Z3 model.
    suffixes = ["" if len(score_cols) == 1 else "_" + core.slug(c) for c in score_cols]
    outputs = []
    for suffix in suffixes:
        outputs.extend(output / (name + suffix + ext) for name, ext in (
            ("filtered", ".csv"), ("filtered", ".txt"),
            ("removed", ".csv"), ("removed", ".txt"), ("audit", ".csv")))
    outputs.extend([output / "runtime.csv", output / "runtime.json", output / "run_settings.json"])
    collisions = [str(p) for p in outputs if p.exists()]
    if collisions and not a.override:
        raise FileExistsError(f"Output files already exist; use --override: {collisions[:3]}")
    output.mkdir(parents=True, exist_ok=True)
    t_smt_init = time.perf_counter()
    kinds = {}
    if a.h and len(records) > 1:
        dcs = [core.parse_dc(r["_raw"]["constraint"]) for r in records]
        dcs, kinds = _smt_schema(dcs, a, rank_settings)
        engine = core.ImplicationEngine(dcs, kinds, a.workers, a.smt_timeout_ms, a.workers_type)
    else:
        engine = None
        if a.h and a.column_types:
            core.LOGGER.warning("No SMT needed; --column-types ignored")
    t_smt_ready = time.perf_counter()

    summaries = []
    try:
        for score, suffix in zip(score_cols, suffixes):
            selected, removed, audit, summary = core.run_filter(records, score, a, thresholds, engine)
            t_write = time.perf_counter()
            fields = headings + [f for f in ADDED_FIELDS if f not in headings]
            _write_csv(output / ("filtered" + suffix + ".csv"), fields, selected)
            _write_csv(output / ("removed" + suffix + ".csv"), fields, removed)
            _write_csv(output / ("audit" + suffix + ".csv"), fields, audit)
            _write_txt(output / ("filtered" + suffix + ".txt"), selected)
            _write_txt(output / ("removed" + suffix + ".txt"), removed)
            summary["runtime_output_seconds"] = time.perf_counter() - t_write
            summary["runtime_score_total_seconds"] = (summary["runtime_score_filter_seconds"] +
                                                       summary["runtime_output_seconds"])
            summaries.append(summary)
            core.LOGGER.info("Filter %s: retained %d, score-removed %d, implied %d",
                             score, summary["accepted"], summary["threshold_removed"],
                             summary["implication_removed"])
    finally:
        if engine is not None:
            engine.close()
    t_done = time.perf_counter()
    timings = {"runtime_total_seconds": t_done - start,
               "runtime_input_read_and_validation_seconds": t_parsed - t_read,
               "runtime_smt_initialization_seconds": t_smt_ready - t_smt_init,
               "runtime_setup_seconds": t_read-start,
               "runtime_all_score_filtering_and_output_seconds": t_done-t_smt_ready,
               "runtime_threshold_seconds": sum(x["runtime_threshold_seconds"] for x in summaries),
               "runtime_implication_seconds": sum(x["runtime_implication_seconds"] for x in summaries),
               "runtime_output_seconds": sum(x["runtime_output_seconds"] for x in summaries),
               **{name: sum(float(x.get(name, 0.0)) for x in summaries) for name in (
                   "runtime_smt_solver_check_cumulative_seconds",
                   "runtime_smt_worker_prepare_cumulative_seconds",
                   "runtime_smt_worker_cleanup_cumulative_seconds",
                   "runtime_smt_dispatch_seconds", "runtime_smt_future_wait_seconds",
                   "runtime_smt_group_generation_seconds", "runtime_smt_result_processing_seconds",
                   "runtime_smt_scheduling_measured_seconds", "runtime_smt_engine_wall_seconds")}}
    timings["smt_checks_executed"] = sum(x["smt_checks"] for x in summaries)
    timings["smt_unknown_executed"] = sum(x["smt_unknown"] for x in summaries)
    z3_version = None
    if engine is not None:
        import z3
        z3_version = z3.get_version_string()
    settings = {"version": VERSION, "python": platform.python_version(), "z3": z3_version,
                "effective_column_types": kinds,
                "comparison_semantics": {"equality": "typed_z3", "ordering": "typed_z3",
                                         "missing": "not_modeled"},
                "ranking": str(a.ranking.resolve()), "score_columns": score_cols,
                **{k: (str(v) if isinstance(v, Path) else v) for k, v in vars(a).items()}}
    (output / "runtime.json").write_text(json.dumps({"timings_seconds": timings,
        "score_summaries": summaries,
        "timing_note": "solver_check_cumulative is the sum of individual solver.check wall durations across all executed calls, including parallel calls; it can exceed implication wall time. Scheduling_measured covers submission, group construction and result processing, not future waits. Future waits can overlap ongoing solver work; do not sum these timings as disjoint phases."}, indent=2), encoding="utf-8")
    (output / "run_settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
    _write_csv(output / "runtime.csv", list(timings), [timings])
    return {"output": output, "timings": timings, "score_summaries": summaries}


def main(argv=None, *, prog=None):
    a = build_parser(prog).parse_args(argv)
    report = run_filter(a)
    print(f"[OK] Filtered ranking -> {report['output']}")
    print(f"Filtering wall time: {report['timings']['runtime_total_seconds']:.3f}s")
    for item in report["score_summaries"]:
        print(f"  {item['score_column']}: kept {item['accepted']}/{item['input_dcs']} "
              f"(score {item['threshold_removed']}, implication {item['implication_removed']})")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
