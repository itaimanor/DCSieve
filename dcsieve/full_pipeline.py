#!/usr/bin/env python3
"""Run ranking followed by filtering, with separate phase timings."""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

from . import rank_only, filter_only


def build_parser(prog=None):
    p = argparse.ArgumentParser(prog=prog, description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    rank_only.add_rank_args(p, common=False)
    filter_only.add_filter_args(p, common=False)
    p.add_argument("--workers", type=int, default=1)
    # A shared override is retained for backward compatibility; otherwise the
    # ranking stage defaults to processes and filtering to threads.
    p.add_argument("--workers-type", choices=("threading", "multiprocessing"), default=None,
                   help="Optional shared worker-type override for BOTH stages")
    p.add_argument("--ranking-workers", type=int, default=None)
    p.add_argument("--ranking-workers-type", choices=("threading", "multiprocessing"),
                   default=None, help="Default: multiprocessing")
    p.add_argument("--filtering-workers", type=int, default=None)
    p.add_argument("--filtering-workers-type", choices=("threading", "multiprocessing"),
                   default=None, help="Default: threading")
    p.add_argument("--order-mode", choices=("auto", "numeric", "string"), default="auto",
                   help="Auto infers numeric or lexicographic ordering per comparison group. Ranking EQ/IQ use text.")
    p.add_argument("--out", type=Path, default=None, help="Pipeline output DIRECTORY (ranking/ + filtering/)")
    p.add_argument("--override", action="store_true")
    p.add_argument("-v", "--verbose", action="count", default=0)
    return p


def run_pipeline(a):
    t0 = time.perf_counter()
    out = a.out or Path(f"{a.data.stem}_{a.constraints.stem}_RF")
    out = Path(out)
    rank_out = out / "ranking"
    filter_out = out / "filtering"
    for p in (out / "runtime.csv", out / "runtime.json"):
        if p.exists() and not a.override:
            raise FileExistsError(f"Output exists (use --override): {p}")
    rank_args = argparse.Namespace(**vars(a))
    filter_args = argparse.Namespace(**vars(a))
    rank_args.workers = a.ranking_workers if a.ranking_workers is not None else a.workers
    filter_args.workers = a.filtering_workers if a.filtering_workers is not None else a.workers
    rank_args.workers_type = a.ranking_workers_type or a.workers_type or "multiprocessing"
    filter_args.workers_type = a.filtering_workers_type or a.workers_type or "threading"
    # Record the actual effective configurations in each stage's settings file.
    ranking = rank_only.run_rank(rank_args, rank_out)
    filter_args.ranking = ranking["files"]["ranked.csv"]
    filtering = filter_only.run_filter(filter_args, filter_out)
    # End-to-end includes both CLI phases, including intermediate I/O.
    total = time.perf_counter() - t0
    timings = {
        "runtime_pipeline_total_seconds": total,
        "runtime_ranking_total_seconds": ranking["timings"]["runtime_total_seconds"],
        "runtime_filtering_total_seconds": filtering["timings"]["runtime_total_seconds"],
        **{f"rank_{k}": v for k, v in ranking["timings"].items()},
        **{f"filter_{k}": v for k, v in filtering["timings"].items()},
    }
    out.mkdir(parents=True, exist_ok=True)
    with (out / "runtime.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(timings))
        writer.writeheader()
        writer.writerow(timings)
    (out / "runtime.json").write_text(json.dumps({"timings_seconds": timings,
        "ranking_worker_config": {"workers": rank_args.workers, "workers_type": rank_args.workers_type},
        "filtering_worker_config": {"workers": filter_args.workers, "workers_type": filter_args.workers_type},
        "ranking": ranking["counts"], "ranking_cache_stats": ranking["cache_stats"],
        "filtering": filtering["score_summaries"]},
        indent=2), encoding="utf-8")
    return out, timings


def main(argv=None, *, prog=None):
    a = build_parser(prog).parse_args(argv)
    out, timings = run_pipeline(a)
    print(f"[OK] Pipeline -> {out}")
    print(f"Ranking: {timings['runtime_ranking_total_seconds']:.3f}s | "
          f"Filtering: {timings['runtime_filtering_total_seconds']:.3f}s | "
          f"End-to-end: {timings['runtime_pipeline_total_seconds']:.3f}s")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
