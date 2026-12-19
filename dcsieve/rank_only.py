#!/usr/bin/env python3
"""Rank one discovered DC set using the DCSieve score."""
from __future__ import annotations

import argparse
import csv
import json
import math
import multiprocessing
import os
import platform
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from . import rank_core as core
from . import histogram_backends as evidence
from . import __version__

VERSION = __version__
SHORT_FIELDS = ["dc_id", "constraint", "PC", "SR", "confidence", "succinctness", "combined_score"]
ABLATIONS = {
    core.GEO3: ("PC", "SR", "confidence"),
    "no_pc": ("SR", "confidence", "succinctness"),
    "no_sr": ("PC", "confidence", "succinctness"),
    "no_confidence": ("PC", "SR", "succinctness"),
    "no_pc_sr": ("confidence", "succinctness"),
}
DETAILED_FIELDS = [
    "rank", "dc_id", "source_line", "constraint", "predicate_count", "PC", "SR",
    "confidence", "succinctness", "combined_score", "CS", "pc_sr_status", "cache_status",
    "violation_pairs", "total_ordered_pairs", "runtime_pair_count_seconds",
    "runtime_cs_seconds", "runtime_pc_seconds", "runtime_sr_seconds",
    "runtime_confidence_seconds", "runtime_q4_aggregation_seconds", "runtime_dc_seconds",
]
_WORKER_FRAME = None
_WORKER_OPTIONS = None
_WORKER_ORDERING_MODES = None
_EVIDENCE_WORKER = None


def add_rank_args(p: argparse.ArgumentParser, *, common: bool = True) -> None:
    p.add_argument("--data", type=Path, required=True, help="Dataset CSV")
    p.add_argument("--constraints", type=Path, required=True, help="One FastADC/HoloClean DC text file")
    p.add_argument("--all-scores", action="store_true",
                   help="Export five geometric ablations and two arithmetic scores; keep DCSieve order")
    p.add_argument("--sample-rows", type=int, default=0, help="0 means entire dataset; no tuple-pair subsampling")
    p.add_argument("--sample-type", choices=("random", "top"), default="random")
    p.add_argument("--seed", type=int, default=42, help="Tuple-sampling and posterior MC seed")
    p.add_argument("--mc-draws", dest="posterior_samples", type=int, default=100_000)
    p.add_argument("--suppression-threshold", type=float, default=0.0,
                   help="If CS < threshold, approximate PC=SR=CS (0 preserves exact enumeration)")
    p.add_argument("--alpha", type=float, default=0.05)
    p.add_argument("--prior-alpha", type=float, default=1.0)
    p.add_argument("--prior-beta", type=float, default=1.0)
    p.add_argument("--cache-mb", type=int, default=256)
    p.add_argument("--batch-size", type=int, default=8)
    p.add_argument("--support-cache-entries", type=int, default=200_000)
    p.add_argument("--posterior-cache-entries", type=int, default=100_000)
    p.add_argument("--max-cached-subset-predicates", type=int, default=12)
    p.add_argument("--histogram-backend", choices=evidence.BACKENDS, default="global_evidence",
                   help="Exact histogram computation backend; all evidence is rebuilt per run")
    p.add_argument("--evidence-max-predicates", type=int, default=48,
                   help="Target predicate-union width per packed global group (up to 63); a single DC may exceed the target")
    p.add_argument("--evidence-max-patterns", type=int, default=250_000,
                   help="Sparse pattern limit per global group; oversized groups split exactly")
    p.add_argument("--indexed-max-equality-predicates", type=int, default=8,
                   help="Above this number of EQ/IQ predicates, use shared exact global evidence")
    p.add_argument("--indexed-max-signatures", type=int, default=512,
                   help="Maximum distinct ordered-value signatures for indexed grouping; above this use global evidence")
    p.add_argument("--block-rows", type=int, default=32)
    p.add_argument("--max-pair-cells", type=int, default=2_000_000)
    p.add_argument("--max-predicates", type=int, default=None,
                   help="Optional DC-length limit; unset by default. Rejects, rather than skips, larger DCs.")
    p.add_argument("--progress-seconds", type=float, default=30.0)
    p.add_argument("--delimiter", default=",")
    p.add_argument("--encoding", default="auto")
    if common:
        p.add_argument("--order-mode", choices=("numeric", "string", "auto"), default="auto",
                       help="Ordering predicates only; auto infers numeric or lexicographic order. EQ/IQ always use text.")
        p.add_argument("--workers", type=int, default=1)
        p.add_argument("--workers-type", choices=("threading", "multiprocessing"), default="multiprocessing")
        p.add_argument("--out", type=Path, default=None, help="Output DIRECTORY")
        p.add_argument("--override", action="store_true")
        p.add_argument("-v", "--verbose", action="count", default=0)


def build_parser(prog=None) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    add_rank_args(p)
    return p


def validate(a):
    if not a.data.is_file() or not a.constraints.is_file():
        raise ValueError("--data and --constraints must be existing files")
    if a.workers < 1 or a.posterior_samples < 100 or a.sample_rows == 1 or a.sample_rows < 0:
        raise ValueError("--workers >= 1, --mc-draws >= 100, --sample-rows = 0 or >=2 required")
    if not 0 <= a.suppression_threshold <= 1 or not 0 < a.alpha < 1:
        raise ValueError("--suppression-threshold must be [0,1], --alpha must be (0,1)")
    if not all(math.isfinite(x) and x > 0 for x in (a.prior_alpha, a.prior_beta)):
        raise ValueError("Beta prior parameters must be finite and strictly positive")
    if a.max_predicates is not None and a.max_predicates < 2:
        raise ValueError("--max-predicates must be at least 2 when specified")
    if (a.cache_mb < 0 or a.batch_size < 1 or a.support_cache_entries < 0 or
        a.posterior_cache_entries < 1 or a.block_rows < 1 or a.max_pair_cells < 1 or
        not 2 <= a.max_cached_subset_predicates <= 20 or
        a.progress_seconds < 0.1 or len(a.delimiter) != 1):
        raise ValueError("Invalid cache, batch, subset or CSV parameter")
    if (not 2 <= a.evidence_max_predicates <= 63 or a.evidence_max_patterns < 1 or
        not 0 <= a.indexed_max_equality_predicates <= 20 or a.indexed_max_signatures < 1):
        raise ValueError("Invalid evidence limits")


def _write_csv(path, fields, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        out = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        out.writeheader()
        out.writerows(rows)


def _proc_init(data_path, encoding, delimiter, indices, options, ordering_modes):
    global _WORKER_FRAME, _WORKER_OPTIONS, _WORKER_ORDERING_MODES
    _WORKER_ORDERING_MODES = ordering_modes
    _WORKER_FRAME, _ = core.load_dataset(data_path, encoding, delimiter)
    _WORKER_FRAME = _WORKER_FRAME.iloc[indices].reset_index(drop=True)
    _WORKER_OPTIONS = options
    _WORKER_OPTIONS.workers = 1
    core.configure_logging(0)


def _proc_run(dcs):
    a = _WORKER_OPTIONS
    evaluator = core.PairEvaluator(_WORKER_FRAME, dcs, a.block_rows, a.max_pair_cells, a.order_mode,
                                   ordering_modes=_WORKER_ORDERING_MODES)
    a._effective_pair_cells = evaluator.block_rows * evaluator.n
    cache = core.RankingCache(a, len(_WORKER_FRAME) * (len(_WORKER_FRAME) - 1))
    return core.rank_phase_one(dcs, evaluator, a, cache), dict(cache.stats)


def _score_evidence(dcs, encoded, shared, indexed_keys, a):
    # Each scoring worker has its own bounded, in-memory caches. The global
    # histogram itself was built once in the parent and is read-only here.
    options = argparse.Namespace(**vars(a))
    options.workers = 1
    evaluator = evidence.EvidenceEvaluator(encoded, shared, indexed_keys, options)
    options._effective_pair_cells = evaluator.block_rows * evaluator.n
    cache = core.RankingCache(options, evaluator.n * (evaluator.n - 1))
    rows = core.rank_phase_one(dcs, evaluator, options, cache)
    stats = Counter(cache.stats)
    stats.update(evaluator.get_stats())
    return rows, dict(stats)


def _evidence_proc_init(encoded, shared, indexed_keys, options):
    global _EVIDENCE_WORKER
    _EVIDENCE_WORKER = (encoded, shared, indexed_keys, options)
    core.configure_logging(options.verbose)


def _evidence_proc_run(dcs):
    return _score_evidence(dcs, *_EVIDENCE_WORKER)


def _distribute_dcs(dcs, workers, canonical_families=False):
    """Keep overlapping predicate sets near one another for process-local reuse."""
    groups = [[] for _ in range(workers)]
    costs = [0] * workers
    assigned = {}
    for dc in sorted(dcs, key=lambda d: (-len(d.predicates), d.id)):
        key = core.canonical_dc(dc)[0] if canonical_families else None
        target = assigned.get(key) if canonical_families else None
        if target is None:
            target = min(range(workers), key=lambda i: (costs[i], i))
            if canonical_families:
                assigned[key] = target
        groups[target].append(dc)
        costs[target] += max(1, 2 ** (min(len(dc.predicates), 15) - 2))
    return [group for group in groups if group]


def run_rank(a, output_dir: Path | None = None):
    """Run ranking, write outputs, and return output paths, stats, and timing (for pipeline)."""
    validate(a)
    core.configure_logging(a.verbose)
    t0 = time.perf_counter()
    output = output_dir or a.out or Path(f"{a.data.stem}_{a.constraints.stem}_ranked_q4")
    output = Path(output)
    files = {n: output / n for n in (
        "ranked.csv", "ranked_detailed.csv", "single_predicate.csv", "runtime.csv",
        "runtime.json", "run_settings.json")}
    if output.exists() and not output.is_dir():
        raise ValueError("--out must be a directory")
    conflicts = [str(x) for x in files.values() if x.exists()]
    if conflicts and not a.override:
        raise FileExistsError(f"Output already exists (use --override): {conflicts[:3]}")
    output.mkdir(parents=True, exist_ok=True)
    t_load = time.perf_counter()
    frame, detected_encoding = core.load_dataset(a.data, a.encoding, a.delimiter)
    if len(frame) < 2:
        raise ValueError("At least two dataset tuples required")
    n_source = len(frame)
    if a.sample_rows and a.sample_rows > n_source:
        raise ValueError(f"--sample-rows {a.sample_rows} exceeds dataset size {n_source}")
    selected = np.arange(n_source)
    if a.sample_rows and a.sample_rows < n_source:
        if a.sample_type == "random":
            rng = np.random.RandomState(a.seed)
            selected = np.sort(rng.choice(n_source, a.sample_rows, replace=False))
        else:
            selected = selected[:a.sample_rows]
        frame = frame.iloc[selected].reset_index(drop=True)
    t_loaded = time.perf_counter()
    t_parse = time.perf_counter()
    parsed_dcs = core.load_constraints(a.constraints)
    all_dcs = core.resolve_columns(parsed_dcs, list(frame.columns))
    column_map = {before.column: after.column
                  for original, resolved in zip(parsed_dcs, all_dcs)
                  if len(resolved.predicates) >= 2
                  for before_pred, after_pred in zip(original.predicates, resolved.predicates)
                  for before, after in ((before_pred.left, after_pred.left),
                                        (before_pred.right, after_pred.right))
                  if before.kind == "column"}
    if a.max_predicates is not None and any(len(dc.predicates) > a.max_predicates for dc in all_dcs):
        raise ValueError(f"DC exceeds --max-predicates {a.max_predicates}")
    multi = [dc for dc in all_dcs if len(dc.predicates) >= 2]
    singles = [dc for dc in all_dcs if len(dc.predicates) == 1]
    if multi:
        largest = max(len(dc.predicates) for dc in multi)
        # Dense histograms use int64 counts and platform-sized array indices.
        max_dense_entries = int(np.iinfo(np.intp).max) // np.dtype(np.int64).itemsize
        if largest > 63 or (1 << largest) > max_dense_entries:
            raise ValueError(f"DC with {largest} predicates exceeds the implementation's representable dense histogram size")
        # Validate duplicate predicate sets BEFORE any expensive counting begins.
        seen = {}
        for dc in multi:
            key, normalized = core.canonical_dc(dc)
            if key in seen:
                core.LOG.info("Duplicate DC #%s is equivalent to #%s; scores will be reused", dc.id, seen[key])
            if len({core.predicate_key(p) for p in normalized.predicates}) != len(dc.predicates):
                raise ValueError(f"DC #{dc.id} contains duplicate predicates")
            seen[key] = dc.id
    t_parsed = time.perf_counter()
    core.LOG.info("Scoring %d DCs; %d singletons set aside; rows %d/%d; workers %d (%s)",
                  len(multi), len(singles), len(frame), n_source, a.workers, a.workers_type)
    t_scoring = time.perf_counter()
    # Infer ordering from the complete scored DC set, not process-local
    # fragments: connected components can otherwise change comparison semantics
    # merely by changing the number of workers or histogram backend.
    ordering_modes = (core.infer_ordering_modes(frame, multi) if a.order_mode == "auto" else
                      {o.column: a.order_mode for dc in multi for pred in dc.predicates
                       if pred.op in core.ORDER_OPS for o in (pred.left, pred.right)
                       if o.kind == "column"})
    evidence_build_wall = 0.0
    if multi and a.histogram_backend != "per_dc":
        t_evidence = time.perf_counter()
        encoded, shared, indexed_keys, stats = evidence.prepare(frame, multi, a, ordering_modes)
        evidence_build_wall = time.perf_counter() - t_evidence
        # Partition whole canonical families together, so duplicate DCs do
        # not cause multiple projections or indexed calculations in workers.
        chunks = _distribute_dcs(multi, min(a.workers, len(multi)), canonical_families=True)
        if len(chunks) > 1 and a.workers_type == "multiprocessing":
            with ProcessPoolExecutor(max_workers=len(chunks), mp_context=multiprocessing.get_context("spawn"),
                                     initializer=_evidence_proc_init,
                                     initargs=(encoded, shared, indexed_keys, a)) as pool:
                pieces = list(pool.map(_evidence_proc_run, chunks))
        elif len(chunks) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(chunks)) as pool:
                futures = [pool.submit(_score_evidence, group, encoded, shared, indexed_keys, a) for group in chunks]
                pieces = [f.result() for f in futures]
        else:
            pieces = [_score_evidence(multi, encoded, shared, indexed_keys, a)]
        rows = [r for block, _ in pieces for r in block]
        for _, part_stats in pieces:
            stats.update(part_stats)
        stats = dict(stats)
    elif a.workers > 1 and a.workers_type == "multiprocessing" and len(multi) > 1:
        chunks = _distribute_dcs(multi, min(a.workers, len(multi)))
        with ProcessPoolExecutor(max_workers=len(chunks), mp_context=multiprocessing.get_context("spawn"),
                                 initializer=_proc_init,
                                 initargs=(str(a.data), a.encoding, a.delimiter, selected, a, ordering_modes)) as pool:
            pieces = list(pool.map(_proc_run, chunks))
        rows = [r for block, _ in pieces for r in block]
        stats = Counter()
        for _, counts in pieces:
            stats.update(counts)
        stats = dict(stats)
    elif multi:
        evaluator = core.PairEvaluator(frame, multi, a.block_rows, a.max_pair_cells, a.order_mode,
                                       ordering_modes=ordering_modes)
        a._effective_pair_cells = evaluator.block_rows * evaluator.n
        cache = core.RankingCache(a, len(frame) * (len(frame)-1))
        rows = core.rank_phase_one(multi, evaluator, a, cache)
        stats = dict(cache.stats)
    else:
        rows, stats = [], {}
    t_scored = time.perf_counter()
    # Stable order: output always desc Q, input position for ties.
    rows.sort(key=lambda r: (-r["combined_score"], r["source_dc_id"]))
    extra_fields = []
    if a.all_scores:
        extra_fields.extend((*ABLATIONS, core.MEAN3, core.MEAN4))
    for rank, r in enumerate(rows, 1):
        r["rank"] = rank
        r["dc_id"] = r["source_dc_id"]
        r["PC"] = r["partition_coupling"]
        r["SR"] = r["subset_reduction"]
        r["CS"] = r["suppression"]
        if a.all_scores:
            values = (r["PC"], r["SR"], r["confidence"], r["succinctness"])
            for name, components in ABLATIONS.items():
                k = len(components)
                r[name] = core.weighted_geometric(tuple(r[c] for c in components), (1 / k,) * k)
            r[core.MEAN3] = core.weighted_arithmetic(values[:3], (1/3,) * 3)
            r[core.MEAN4] = core.weighted_arithmetic(values, core.Q4_WEIGHTS)
    _write_csv(files["ranked.csv"], SHORT_FIELDS + extra_fields, rows)
    _write_csv(files["ranked_detailed.csv"], DETAILED_FIELDS + extra_fields, rows)
    _write_csv(files["single_predicate.csv"], ["dc_id", "source_line", "constraint", "reason"], [
        {"dc_id": dc.id, "source_line": dc.line, "constraint": dc.original,
         "reason": "single_predicate_excluded"} for dc in singles])
    t_written = time.perf_counter()
    # Cache measures sum across worker processes; these are cumulative durations,
    # NOT wall-clock stages. Histogram retrieval includes projection work.
    cache_timing_keys = (
        "cache_histogram_cover_lookup_seconds", "cache_histogram_retrieval_inclusive_seconds",
        "cache_histogram_projection_compute_seconds", "cache_histogram_store_seconds",
        "cache_support_lookup_seconds", "cache_support_store_seconds",
        "cache_posterior_lookup_seconds", "cache_posterior_compute_seconds",
        "cache_posterior_hit_wait_seconds", "cache_posterior_eviction_seconds",
        "cache_basic_support_attempt_inclusive_seconds",
        "cache_full_support_attempt_inclusive_seconds",
        "fresh_histogram_batch_compute_seconds", "evidence_histogram_batch_seconds",
        "evidence_prepare_seconds", "global_evidence_scan_seconds",
        "global_evidence_histogram_seconds", "indexed_evidence_histogram_seconds",
        "indexed_group_compute_seconds",
    )
    timings = {
        "runtime_total_seconds": t_written - t0,
        "runtime_data_load_and_sampling_seconds": t_loaded - t_load,
        "runtime_parsing_seconds": t_parsed - t_parse,
        "runtime_scoring_wall_seconds": t_scored - t_scoring,
        "runtime_evidence_build_wall_seconds": evidence_build_wall,
        "runtime_sort_and_write_seconds": t_written - t_scored,
        "runtime_setup_seconds": t_load - t0,
        "sum_dc_pair_count_seconds": sum(r["runtime_pair_count_seconds"] for r in rows),
        "sum_dc_cs_seconds": sum(r["runtime_cs_seconds"] for r in rows),
        "sum_dc_pc_seconds": sum(r["runtime_pc_seconds"] for r in rows),
        "sum_dc_sr_seconds": sum(r["runtime_sr_seconds"] for r in rows),
        "sum_dc_confidence_seconds": sum(r["runtime_confidence_seconds"] for r in rows),
        "sum_dc_q4_aggregation_seconds": sum(r["runtime_q4_aggregation_seconds"] for r in rows),
        **{k: float(stats.get(k, 0.0)) for k in cache_timing_keys},
    }
    timings["cache_lookup_and_maintenance_cumulative_seconds"] = sum(timings[k] for k in (
        "cache_histogram_cover_lookup_seconds", "cache_support_lookup_seconds",
        "cache_support_store_seconds", "cache_histogram_store_seconds",
        "cache_posterior_lookup_seconds", "cache_posterior_eviction_seconds",
        "cache_posterior_hit_wait_seconds")) + max(0.0, timings["cache_histogram_retrieval_inclusive_seconds"] - timings["cache_histogram_projection_compute_seconds"])
    timings["cache_reused_projection_computation_cumulative_seconds"] = timings["cache_histogram_projection_compute_seconds"]
    timings["cache_posterior_miss_computation_cumulative_seconds"] = timings["cache_posterior_compute_seconds"]
    # Flatten the most useful cache reuse counters for experiment-summary CSVs.
    cache_count_fields = (
        "posterior_hits", "posterior_misses", "posterior_evictions",
        "support_hits", "support_misses", "support_stores", "support_evictions",
        "histogram_projections", "histogram_exact_hits", "histogram_parent_hits",
        "histogram_lookup_misses", "histogram_cover_hits", "histogram_cover_misses",
        "histogram_stores", "histogram_evictions", "fresh_histograms",
        "basic_support_reuses", "full_support_reuses", "support_shortcuts", "pairwise_batches",
        "evidence_histogram_batches", "global_evidence_groups", "global_evidence_scan_attempts",
        "global_evidence_split_retries", "global_evidence_patterns", "global_evidence_predicates_sum",
        "global_evidence_histograms", "indexed_evidence_histograms", "indexed_eligible_dcs",
        "indexed_fallback_dcs", "indexed_group_computations", "indexed_group_cache_hits",
        "indexed_group_cache_evictions", "indexed_signature_pairs",
    )
    counts = {"histogram_backend": a.histogram_backend, "source_rows": n_source, "scored_rows": len(frame), "ranked_dcs": len(rows),
              "single_predicate_dcs": len(singles), "evaluated_ordered_pairs_per_dc": len(frame)*(len(frame)-1),
              **{f"cache_{k}": int(stats.get(k, 0)) for k in cache_count_fields}}
    settings = {"version": VERSION, "combined_score_definition": "Q4_weighted_geometric",
                "combined_score_weights": dict(zip(("PC", "SR", "confidence", "succinctness"), core.Q4_WEIGHTS)),
                "succinctness_definition": "Distinct symbol count on original resolved DC (4/length, capped at 1; constants included if present)", "python": platform.python_version(), "numpy": np.__version__,
                "pandas": pd.__version__, "column_map": column_map,
                "effective_ordering_modes": ordering_modes or {},
                "comparison_semantics": {"equality": "raw_text", "ordering": "numeric_float_or_lexicographic",
                                         "missing": "predicate_false"},
                "dataset": str(a.data.resolve()),
                "constraints": str(a.constraints.resolve()), "encoding_used": detected_encoding,
                **{k: (str(v) if isinstance(v, Path) else v) for k, v in vars(a).items() if not k.startswith('_')}}
    payload = {"timings_seconds": timings, "counts": counts, "cache_stats": stats,
               "note": "Cache durations are cumulative per worker; never sum with phase wall time. Histogram retrieval is inclusive of projection compute; the lookup/maintenance total excludes that projection component. Posterior miss compute is productive computation, not overhead. Cache-hit savings cannot be measured directly without a cache-disabled baseline. For evidence backends, runtime_evidence_build_wall_seconds includes shared scan preparation, paid once per run; per-DC pair-count time includes projection/index construction but not this shared preprocessing. Evidence component timers can overlap or be nested; all evidence and caches are run-local."}
    files["runtime.json"].write_text(json.dumps(payload, indent=2), encoding="utf-8")
    files["run_settings.json"].write_text(json.dumps(settings, indent=2), encoding="utf-8")
    _write_csv(files["runtime.csv"], list(timings) + list(counts), [{**timings, **counts}])
    core.LOG.info("Finished ranking in %.3fs", timings["runtime_total_seconds"])
    return {"files": files, "output": output, "counts": counts, "timings": timings, "cache_stats": stats}


def main(argv=None, *, prog=None):
    a = build_parser(prog).parse_args(argv)
    report = run_rank(a)
    print(f"[OK] Ranked {report['counts']['ranked_dcs']} DCs; {report['counts']['single_predicate_dcs']} singletons excluded")
    print(f"Output: {report['output'] / 'ranked.csv'}")
    print(f"Ranking wall time: {report['timings']['runtime_total_seconds']:.3f}s")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
