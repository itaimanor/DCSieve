#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
HoloClean Repair + Clean-Ground-Truth Evaluation v1.1.1
=======================================================

Repairs one dirty CSV using a supplied denial-constraint set, saves the repaired
CSV in the same schema/row order as the dirty input, and evaluates the repair
against a clean ground-truth CSV.

Designed for the public HoloClean API:
    https://github.com/HoloClean/holoclean

Python compatibility target: Python 3.7+ (matching the public HoloClean codebase).

Main outputs under --out:
    repaired.csv
        Repaired dataset, same row count / columns / column order as dirty input.

    summary.csv
        One-row overall metrics.

    per_attribute.csv
        The same metrics broken down by attribute.

    metrics.json
        Overall + per-attribute metrics and non-secret run configuration.

    cell_details.csv             (only with --save-cell-details)
        Cells that were originally dirty and/or changed by the repair.

Key evaluation definitions
--------------------------
Let C = clean, D = dirty, R = repaired.

Originally dirty cell:
    D != C

Originally clean cell:
    D == C

Fixed dirty cell:
    D != C and R == C

Unresolved dirty cell:
    D != C and R != C

Changed-but-still-wrong dirty cell:
    D != C and R != D and R != C

Harmed clean cell:
    D == C and R != C

Harm rate:
    harmed clean cells / originally clean cells

For each of the three pairwise comparisons (D vs C, R vs C, R vs D), the script
also reports:
    * different cells overall (count/rate, total + per attribute)
    * similar cells overall
    * different cells restricted to the originally dirty cells
    * similar cells restricted to the originally dirty cells

Notes on featurizer weights
---------------------------
The public HoloClean Featurizer base class exposes init_weight.  This script
passes a separate --*-weight value to each selected featurizer:
    init, occur, freq, constraint

For InitAttrFeaturizer the public implementation is non-learnable, so its weight
is fixed.  The other featurizers are learnable; their supplied weight is the
initial model weight.
"""
from __future__ import print_function

import argparse
import json
import hashlib
import datetime
import platform
import socket
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from collections import defaultdict
import os
import re
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd


VERSION = "1.1.1"
EMPTY_ERROR_MARKERS = (
    "Detected errors dataframe is empty",
    "detected errors dataframe is empty",
)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def parse_csv_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    value = str(value).strip()
    if not value:
        return []
    return [x.strip() for x in value.split(",") if x.strip()]


def safe_name(text, max_len=70):
    text = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(text))
    text = re.sub(r"_+", "_", text).strip("_")
    return (text or "run")[:max_len]


def safe_rate(numer, denom):
    numer = float(numer or 0.0)
    denom = float(denom or 0.0)
    return numer / denom if denom > 0 else 0.0


def count_true(mask):
    return int(mask.values.sum())


def log(args, level, message):
    if int(args.verbose or 0) >= int(level):
        print("[hc-eval] {}".format(message), flush=True)


def add_repo_to_path(repo_root):
    root = Path(repo_root or os.getcwd()).resolve()
    if not (root / 'holoclean.py').is_file() or not (root / '__init__.py').is_file():
        raise RuntimeError('HoloClean repository must contain holoclean.py and __init__.py: {}'.format(root))
    # The package is imported via its parent; sibling dataset/detect/domain modules
    # are imported directly by the historical upstream implementation.
    for directory in (str(root), str(root.parent)):
        if directory in sys.path:
            sys.path.remove(directory)
        sys.path.insert(0, directory)
    return root


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def file_sha256(path):
    digest = hashlib.sha256()
    with open(str(path), 'rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def source_tree_sha256(repo_root):
    root = Path(repo_root).resolve()
    manifest = []
    for path in sorted(root.rglob('*.py')):
        if any(part in ('.git', '__pycache__', '.venv', 'envs') for part in path.relative_to(root).parts):
            continue
        manifest.append({'path': str(path.relative_to(root)), 'sha256': file_sha256(path)})
    digest = hashlib.sha256()
    for item in manifest:
        digest.update((item['path'] + '\0' + item['sha256'] + '\n').encode('utf-8'))
    return digest.hexdigest(), manifest


def input_provenance(args, root):
    tree_hash, manifest = source_tree_sha256(root)
    try:
        packages = subprocess.check_output(
            [sys.executable, '-m', 'pip', 'freeze', '--disable-pip-version-check'],
            stderr=subprocess.STDOUT, universal_newlines=True, timeout=60,
        ).splitlines()
    except Exception as exc:
        packages = ['[unavailable: {}]'.format(str(exc))]
    slurm_keys = ('SLURM_JOB_ID', 'SLURM_ARRAY_JOB_ID', 'SLURM_ARRAY_TASK_ID',
                  'SLURM_JOB_PARTITION', 'SLURM_CPUS_PER_TASK', 'SLURM_MEM_PER_NODE',
                  'SLURM_JOB_NODELIST')
    return {
        'wrapper_version': VERSION,
        'started_at_utc': utc_now(),
        'host': socket.gethostname(),
        'platform': platform.platform(),
        'python': sys.version,
        'python_executable': sys.executable,
        'working_directory': os.getcwd(),
        'slurm': {name: os.environ[name] for name in slurm_keys if name in os.environ},
        'inputs': {
            name: {'path': os.path.abspath(getattr(args, name)),
                   'sha256': file_sha256(getattr(args, name))}
            for name in ('clean', 'dirty', 'constraints')
        },
        'source': {'directory': str(root), 'sha256_python_tree': tree_hash,
                   'files_hashed': len(manifest), 'python_file_hashes': manifest},
        'installed_packages': packages,
    }


def check_db_port(args):
    # Our provisioned HoloClean dataset/dbengine.py uses:
    # port = int(os.environ.get('PGPORT', '5432'))
    env_port = os.environ.get('PGPORT')
    if args.db_port is not None:
        if not (1 <= args.db_port <= 65535):
            raise ValueError('--db-port must be in 1..65535')
        if env_port and int(env_port) != args.db_port:
            raise RuntimeError('PGPORT={} conflicts with --db-port={}'.format(env_port, args.db_port))
        os.environ['PGPORT'] = str(args.db_port)
    elif env_port:
        try:
            val = int(env_port)
        except ValueError:
            raise ValueError('PGPORT must be an integer, got {!r}'.format(env_port))
        if not (1 <= val <= 65535):
            raise ValueError('PGPORT must be in 1..65535')
    return int(os.environ.get('PGPORT', '5432'))


def verify_db_engine_port(hc, wanted_port):
    engine = hc.ds.engine.engine
    actual_port = engine.url.port or 5432
    if int(actual_port) != int(wanted_port):
        raise RuntimeError(
            'HoloClean SQLAlchemy engine is using port {}, expected {}. '
            'Ensure dataset/dbengine.py forwards PGPORT to the SQLAlchemy URL.'.format(actual_port, wanted_port)
        )

def read_dc_lines(path):
    lines = []
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("//"):
                continue
            lines.append(line)
    return lines


@contextmanager
def staged_output_dir(target, override):
    target = os.path.abspath(target)
    if target in ('/', os.path.expanduser('~')):
        raise ValueError('Unsafe --out directory: {}'.format(target))
    if os.path.islink(target):
        raise ValueError('--out must not be a symlink: {}'.format(target))
    if os.path.isfile(target):
        raise ValueError('--out is a file, not a directory: {}'.format(target))
    if os.path.isdir(target) and os.listdir(target) and not override:
        raise RuntimeError('Output directory is not empty: {} (use --override)'.format(target))
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=os.path.basename(target) + '.staging.', dir=parent)
    try:
        yield stage
        # Promotion occurs ONLY once the entire run and all outputs succeed.
        backup = None
        if os.path.exists(target):
            backup = '{}.backup.{}'.format(target, uuid.uuid4().hex)
            os.replace(target, backup)
        try:
            os.replace(stage, target)
        except BaseException:
            if backup and not os.path.exists(target):
                os.replace(backup, target)
            raise
        if backup:
            shutil.rmtree(backup)
    finally:
        if os.path.isdir(stage):
            shutil.rmtree(stage)

# ---------------------------------------------------------------------------
# Input loading / alignment
# ---------------------------------------------------------------------------

def read_csv_as_strings(path, na_values=None):
    kwargs = {"dtype": str}
    if na_values is not None:
        kwargs["na_values"] = na_values
    return pd.read_csv(path, **kwargs)


def validate_same_schema(clean_df, dirty_df):
    clean_cols = list(clean_df.columns)
    dirty_cols = list(dirty_df.columns)
    if set(clean_cols) != set(dirty_cols):
        only_clean = [c for c in clean_cols if c not in dirty_cols]
        only_dirty = [c for c in dirty_cols if c not in clean_cols]
        raise ValueError(
            "Clean and dirty CSVs must have the same columns. "
            "Only in clean: {}; only in dirty: {}".format(only_clean, only_dirty)
        )


def align_clean_to_dirty(clean_df, dirty_df, key_cols):
    """Return clean rows aligned to dirty row order.

    Without key columns, row-order alignment is used and row counts must match.
    With key columns, keys must be unique and the key sets must match exactly.
    """
    validate_same_schema(clean_df, dirty_df)
    key_cols = list(key_cols or [])

    if not key_cols:
        if len(clean_df) != len(dirty_df):
            raise ValueError(
                "Clean and dirty CSVs have different row counts ({} vs {}). "
                "Provide --key-cols if they contain the same rows in different order.".format(
                    len(clean_df), len(dirty_df)
                )
            )
        return clean_df[list(dirty_df.columns)].reset_index(drop=True)

    for col in key_cols:
        if col not in clean_df.columns or col not in dirty_df.columns:
            raise ValueError("Key column '{}' must exist in both clean and dirty CSVs.".format(col))

    if clean_df.duplicated(subset=key_cols).any():
        raise ValueError("Clean CSV has duplicate --key-cols values: {}".format(key_cols))
    if dirty_df.duplicated(subset=key_cols).any():
        raise ValueError("Dirty CSV has duplicate --key-cols values: {}".format(key_cols))

    clean_idx = clean_df.set_index(key_cols, drop=False)
    dirty_idx = dirty_df.set_index(key_cols, drop=False)

    missing_from_clean = dirty_idx.index.difference(clean_idx.index)
    missing_from_dirty = clean_idx.index.difference(dirty_idx.index)
    if len(missing_from_clean) or len(missing_from_dirty):
        raise ValueError(
            "Clean and dirty key sets differ. Missing from clean: {}; missing from dirty: {}".format(
                len(missing_from_clean), len(missing_from_dirty)
            )
        )

    aligned = clean_idx.reindex(dirty_idx.index)
    aligned = aligned[list(dirty_df.columns)].reset_index(drop=True)
    return aligned


def choose_compare_columns(args, dirty_df):
    requested = parse_csv_list(args.compare_cols)
    ignore = set(parse_csv_list(args.ignore_cols))
    key_cols = set(parse_csv_list(args.key_cols))

    if requested:
        missing = [c for c in requested if c not in dirty_df.columns]
        if missing:
            raise ValueError("--compare-cols contains missing columns: {}".format(missing))
        compare_cols = [c for c in requested if c not in ignore]
    else:
        # Stable row identifiers are alignment metadata by default, not repair targets.
        compare_cols = [c for c in dirty_df.columns if c not in ignore and c not in key_cols]

    if not compare_cols:
        raise ValueError("No columns remain for evaluation after --compare-cols/--ignore-cols/--key-cols.")
    return compare_cols


# ---------------------------------------------------------------------------
# HoloClean featurizer / session control
# ---------------------------------------------------------------------------

def selected_featurizer_names(args):
    names = [x.lower() for x in parse_csv_list(args.featurizers)]
    aliases = {
        "initattr": "init",
        "init_attr": "init",
        "initial": "init",
        "occurattr": "occur",
        "occur_attr": "occur",
        "occurrence": "occur",
        "frequency": "freq",
        "constraintfeat": "constraint",
        "constraint_featurizer": "constraint",
    }
    names = [aliases.get(x, x) for x in names]
    allowed = ["init", "occur", "freq", "constraint"]
    bad = [x for x in names if x not in allowed]
    if bad:
        raise ValueError("Unknown featurizer(s): {}. Allowed: {}".format(bad, allowed))
    if not names:
        raise ValueError("At least one featurizer must be selected.")

    # De-duplicate without changing the requested order.
    out = []
    for name in names:
        if name not in out:
            out.append(name)
    return out


def build_featurizers(args):
    from repair.featurize import (
        InitAttrFeaturizer,
        OccurAttrFeaturizer,
        FreqFeaturizer,
        ConstraintFeaturizer,
    )

    names = selected_featurizer_names(args)
    items = []
    for name in names:
        if name == "init":
            items.append(InitAttrFeaturizer(init_weight=args.init_weight))
        elif name == "occur":
            items.append(OccurAttrFeaturizer(init_weight=args.occur_weight))
        elif name == "freq":
            items.append(FreqFeaturizer(init_weight=args.freq_weight))
        elif name == "constraint":
            items.append(ConstraintFeaturizer(init_weight=args.constraint_weight))
    return items


def build_detectors(value):
    from detect import NullDetector, ViolationDetector

    names = [x.lower() for x in parse_csv_list(value)]
    if not names:
        raise ValueError("At least one detector is required.")
    allowed = ["null", "violation"]
    bad = [x for x in names if x not in allowed]
    if bad:
        raise ValueError("Unknown detector(s): {}. Allowed: {}".format(bad, allowed))

    detectors = []
    if "null" in names:
        detectors.append(NullDetector())
    if "violation" in names:
        detectors.append(ViolationDetector())
    return detectors


def build_holoclean_session(args):
    import holoclean
    kwargs = dict(
        db_user=args.db_user, db_pwd=args.db_pwd, db_name=args.db_name,
        db_host=args.db_host, domain_thresh_1=args.domain_thresh_1,
        domain_thresh_2=args.domain_thresh_2,
        weak_label_thresh=args.weak_label_thresh, max_domain=args.max_domain,
        cor_strength=args.cor_strength, nb_cor_strength=args.nb_cor_strength,
        epochs=args.epochs, weight_decay=args.weight_decay,
        learning_rate=args.learning_rate, threads=args.threads,
        batch_size=args.batch_size, verbose=False,
        timeout=args.timeout, feature_norm=args.feature_norm,
        weight_norm=args.weight_norm, print_fw=args.print_fw, seed=args.seed,
    )
    # Do not pass db_port to HoloClean(**kwargs); the supplied engine patch
    # reads PGPORT and upstream HoloClean ignores unknown kwargs.
    return holoclean.HoloClean(**kwargs).session


@contextmanager
def time_repair_phases(hc, timings):
    """Instrument HoloClean's *actual* public repair_errors method calls.

    No custom repair sequence; wraps the established upstream components.
    """
    methods = [
        (hc.repair_engine, 'setup_featurized_ds', 'featurization_seconds'),
        (hc.repair_engine, 'setup_repair_model', 'model_setup_seconds'),
        (hc.repair_engine, 'fit_repair_model', 'training_seconds'),
        (hc.repair_engine, 'infer_repairs', 'inference_seconds'),
        (hc.ds, 'get_inferred_values', 'collect_inferred_values_seconds'),
        (hc.ds, 'get_repaired_dataset', 'store_repaired_dataset_seconds'),
        (hc.repair_engine, 'get_featurizer_weights', 'get_feature_weights_seconds'),
    ]
    originals = []
    for obj, name, metric in methods:
        if not hasattr(obj, name):
            continue
        original = getattr(obj, name)
        def traced(*a, _orig=original, _metric=metric, **kw):
            t = time.perf_counter()
            try:
                return _orig(*a, **kw)
            finally:
                timings[_metric] = round(time.perf_counter() - t, 6)
        originals.append((obj, name, original))
        setattr(obj, name, traced)
    try:
        yield
    finally:
        for obj, name, original in originals:
            setattr(obj, name, original)


def aux_dataframe(hc, tab, required=True):
    from dataset import AuxTables
    table = hc.ds.aux_table.get(getattr(AuxTables, tab))
    if table is None or getattr(table, 'df', None) is None:
        if required:
            raise RuntimeError('Missing HoloClean auxiliary table: {}. '
                               'Cannot report candidate coverage safely.'.format(tab))
        return None
    # Preserve the existing HoloClean dataframe rather than doubling large
    # post-pruning candidate tables in memory. The caller does not mutate it.
    return table.df


def run_holoclean(args, wanted_port):
    """Return status, raw df, repaired df, detected df, options df, timings."""
    timings = {}
    t0 = time.perf_counter()
    t = time.perf_counter()
    hc = build_holoclean_session(args)
    timings['session_initialization_seconds'] = time.perf_counter() - t
    verify_db_engine_port(hc, wanted_port)
    def phase(label, fn):
        started = time.perf_counter()
        try:
            return fn()
        finally:
            timings[label] = round(time.perf_counter() - started, 6)

    log(args, 1, 'Loading dirty dataset into HoloClean...')
    phase('load_data_seconds', lambda: hc.load_data(
        safe_name(args.dataset_name), args.dirty, na_values=args.na_values,
        entity_col=args.entity_col, src_col=args.src_col))
    log(args, 1, 'Loading denial constraints...')
    def load_dcs():
        hc.load_dcs(args.constraints)
        hc.ds.set_constraints(hc.get_dcs())
    phase('load_dcs_seconds', load_dcs)
    detected = None
    candidates = None
    log(args, 1, 'Detecting errors...')
    try:
        phase('error_detection_seconds', lambda: hc.detect_errors(build_detectors(args.detectors)))
    except Exception as exc:
        if any(marker in str(exc) for marker in EMPTY_ERROR_MARKERS):
            log(args, 1, 'No detected errors. Skipping domain and model.')
            raw = hc.ds.raw_data.df.copy()
            timings['holoclean_total_seconds'] = round(time.perf_counter() - t0, 6)
            return 'no_detected_errors', raw, raw.copy(), None, None, timings
        raise
    detected = aux_dataframe(hc, 'dk_cells')
    log(args, 1, 'Preparing candidate domains...')
    phase('domain_setup_seconds', hc.setup_domain)
    candidates = aux_dataframe(hc, 'pos_values')
    log(args, 1, 'Repairing with HoloClean...')
    def do_repair():
        with time_repair_phases(hc, timings):
            hc.repair_errors(build_featurizers(args))
    phase('repair_total_seconds', do_repair)
    raw = hc.ds.raw_data.df.copy()
    repaired = hc.ds.repaired_data.df.copy()
    timings['holoclean_total_seconds'] = round(time.perf_counter() - t0, 6)
    return 'ok', raw, repaired, detected, candidates, timings

# ---------------------------------------------------------------------------
# Convert HoloClean's internal table back to the user's CSV shape
# ---------------------------------------------------------------------------

def align_hc_rows(dirty_df, internal_df, args):
    """Convert a HoloClean internal dataframe to dirty-input row order."""
    internal = internal_df.copy()
    n = len(dirty_df)
    if '_tid_' not in internal.columns:
        raise RuntimeError('HoloClean internal table lacks _tid_')
    if args.entity_col:
        col = args.entity_col
        if col not in dirty_df.columns:
            raise ValueError('Invalid --entity-col: {}'.format(col))
        if dirty_df[col].duplicated().any():
            raise ValueError('--entity-col must be unique for this repair evaluator')
        # HoloClean normalizes input CSV strings; align keys in its representation.
        target = [hc_norm(x) for x in dirty_df[col]]
        observed = [hc_norm(x) for x in internal['_tid_']]
        if len(set(target)) != n or len(set(observed)) != n or set(target) != set(observed):
            raise ValueError('Entity IDs do not map one-to-one between dirty input and HoloClean')
        internal['_align_key_'] = observed
        internal = internal.set_index('_align_key_').reindex(target).reset_index(drop=True)
        internal = internal.drop(columns=['_tid_'])
        internal[col] = dirty_df[col].values
        row_ids = target
    else:
        numeric = pd.to_numeric(internal['_tid_'], errors='coerce')
        if numeric.isnull().any() or (numeric != numeric.astype(int)).any():
            raise ValueError('Invalid numeric _tid_ in HoloClean output')
        idx = numeric.astype(int)
        if idx.duplicated().any() or set(idx.tolist()) != set(range(n)):
            raise ValueError('HoloClean output _tid_ does not match dirty input')
        internal['_align_key_'] = idx.values
        internal = internal.set_index('_align_key_').reindex(range(n)).reset_index(drop=True)
        internal = internal.drop(columns=['_tid_'])
        row_ids = list(range(n))
    return internal, row_ids


def restore_repaired_to_original(dirty_df, raw_internal, repaired_internal, args):
    """Preserve original dirty bytes/strings except where HoloClean truly inferred a change.

    Compare HoloClean's raw and repaired INTERNAL values, not normalized output
    against original CSV.  Avoid confusing lowercasing/whitespace with repairs.
    """
    raw, row_ids = align_hc_rows(dirty_df, raw_internal, args)
    rep, _ = align_hc_rows(dirty_df, repaired_internal, args)
    missing = [col for col in dirty_df.columns if col not in rep.columns or col not in raw.columns]
    restored_cols = []
    for col in missing:
        if not dirty_df[col].isnull().all():
            raise ValueError('Missing non-null input column in HoloClean: {!r}'.format(col))
        restored_cols.append(col)
    restored = dirty_df.copy().reset_index(drop=True)
    inferred_changes = pd.DataFrame(False, index=range(len(dirty_df)), columns=dirty_df.columns)
    for col in dirty_df.columns:
        if col in missing or col == args.entity_col or col == args.src_col:
            continue
        before = raw[col].map(hc_norm)
        after = rep[col].map(hc_norm)
        changed = before.ne(after)
        inferred_changes[col] = changed.values
        if changed.any():
            vals = rep.loc[changed, col].map(from_hc_value)
            restored.loc[changed, col] = vals.values
    return restored, inferred_changes, restored_cols, row_ids


def from_hc_value(value):
    if pd.isnull(value) or str(value) == '_nan_':
        return np.nan
    return str(value)


def hc_norm(value):
    if pd.isnull(value) or str(value) == '_nan_':
        return '\x00HC_NULL\x00'
    return str(value).strip().lower()

# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def canonicalize_frame(df, cols, null_token, strip_strings=False, case_insensitive=False):
    out = pd.DataFrame(index=range(len(df)))
    for col in cols:
        s = df[col].reset_index(drop=True)
        s = s.where(~s.isnull(), null_marker(null_token, case_insensitive)).astype(str)
        if strip_strings:
            s = s.str.strip()
        if case_insensitive:
            s = s.str.lower()
        out[col] = s
    return out


def pairwise_metrics(name, left, right, original_dirty_mask):
    diff = left.ne(right)
    same = ~diff
    dirty_total = count_true(original_dirty_mask)
    diff_dirty = count_true(diff & original_dirty_mask)
    same_dirty = count_true(same & original_dirty_mask)
    total = int(diff.shape[0] * diff.shape[1])
    diff_total = count_true(diff)

    return {
        "{}_different_cells".format(name): diff_total,
        "{}_different_rate".format(name): safe_rate(diff_total, total),
        "{}_similar_cells".format(name): total - diff_total,
        "{}_different_on_original_dirty_cells".format(name): diff_dirty,
        "{}_different_on_original_dirty_rate".format(name): safe_rate(diff_dirty, dirty_total),
        "{}_similar_on_original_dirty_cells".format(name): same_dirty,
        "{}_similar_on_original_dirty_rate".format(name): safe_rate(same_dirty, dirty_total),
    }


def evaluate_repair(clean_df, dirty_df, repaired_df, compare_cols, args):
    if len(clean_df) != len(dirty_df) or len(dirty_df) != len(repaired_df):
        raise ValueError("Clean, dirty, and repaired frames must have the same number of aligned rows.")

    clean = canonicalize_frame(
        clean_df, compare_cols, args.null_token, args.strip_strings, args.case_insensitive
    )
    dirty = canonicalize_frame(
        dirty_df, compare_cols, args.null_token, args.strip_strings, args.case_insensitive
    )
    repaired = canonicalize_frame(
        repaired_df, compare_cols, args.null_token, args.strip_strings, args.case_insensitive
    )

    original_dirty = dirty.ne(clean)
    original_clean = ~original_dirty
    repaired_vs_clean_diff = repaired.ne(clean)
    repaired_vs_dirty_diff = repaired.ne(dirty)

    fixed_dirty = original_dirty & repaired.eq(clean)
    unresolved_dirty = original_dirty & repaired.ne(clean)
    changed_dirty = original_dirty & repaired.ne(dirty)
    unchanged_dirty = original_dirty & repaired.eq(dirty)
    changed_but_still_wrong = original_dirty & repaired.ne(dirty) & repaired.ne(clean)
    harmed_clean = original_clean & repaired.ne(clean)
    untouched_clean = original_clean & repaired.eq(clean)

    total_cells = int(len(dirty_df) * len(compare_cols))
    dirty_cells = count_true(original_dirty)
    clean_cells = count_true(original_clean)
    fixed_count = count_true(fixed_dirty)
    unresolved_count = count_true(unresolved_dirty)
    harmed_count = count_true(harmed_clean)
    final_wrong = count_true(repaired_vs_clean_diff)
    repair_changed = count_true(repaired_vs_dirty_diff)

    summary = {
        "rows": int(len(dirty_df)),
        "attributes_compared": int(len(compare_cols)),
        "total_compared_cells": total_cells,
        "original_dirty_cells": dirty_cells,
        "original_dirty_rate": safe_rate(dirty_cells, total_cells),
        "original_clean_cells": clean_cells,
        "fixed_dirty_cells": fixed_count,
        "fixed_dirty_rate": safe_rate(fixed_count, dirty_cells),
        "unresolved_dirty_cells": unresolved_count,
        "unresolved_dirty_rate": safe_rate(unresolved_count, dirty_cells),
        "changed_original_dirty_cells": count_true(changed_dirty),
        "unchanged_original_dirty_cells": count_true(unchanged_dirty),
        "changed_but_still_wrong_dirty_cells": count_true(changed_but_still_wrong),
        "repair_changed_cells_total": repair_changed,
        "harmed_clean_cells": harmed_count,
        "harm_rate": safe_rate(harmed_count, clean_cells),
        "untouched_clean_cells": count_true(untouched_clean),
        "final_wrong_cells_vs_clean": final_wrong,
        "final_wrong_rate_vs_clean": safe_rate(final_wrong, total_cells),
        "net_wrong_cell_reduction": int(dirty_cells - final_wrong),
    }
    # A correct repair is an actually changed, originally erroneous cell now correct.
    successful_edits = count_true(fixed_dirty & repaired_vs_dirty_diff)
    summary['correct_repair_changes'] = successful_edits
    summary['repair_precision'] = safe_rate(successful_edits, repair_changed)
    summary['repair_recall'] = safe_rate(successful_edits, dirty_cells)
    p = summary['repair_precision']
    r = summary['repair_recall']
    summary['repair_f1'] = (2 * p * r / (p + r)) if p + r else 0.0
    summary['net_improvement_rate'] = safe_rate(dirty_cells - final_wrong, dirty_cells)
    summary.update(pairwise_metrics("dirty_vs_clean", dirty, clean, original_dirty))
    summary.update(pairwise_metrics("repaired_vs_clean", repaired, clean, original_dirty))
    summary.update(pairwise_metrics("repaired_vs_dirty", repaired, dirty, original_dirty))

    per_attr_rows = []
    for col in compare_cols:
        od = original_dirty[[col]]
        oc = original_clean[[col]]
        f = fixed_dirty[[col]]
        u = unresolved_dirty[[col]]
        cd = changed_dirty[[col]]
        ud = unchanged_dirty[[col]]
        ww = changed_but_still_wrong[[col]]
        hc = harmed_clean[[col]]
        tc = untouched_clean[[col]]
        rvc = repaired_vs_clean_diff[[col]]
        rvd = repaired_vs_dirty_diff[[col]]

        attr_dirty = count_true(od)
        attr_clean = count_true(oc)
        row = {
            "attribute": col,
            "total_cells": int(len(dirty_df)),
            "original_dirty_cells": attr_dirty,
            "original_dirty_rate": safe_rate(attr_dirty, len(dirty_df)),
            "original_clean_cells": attr_clean,
            "fixed_dirty_cells": count_true(f),
            "fixed_dirty_rate": safe_rate(count_true(f), attr_dirty),
            "unresolved_dirty_cells": count_true(u),
            "unresolved_dirty_rate": safe_rate(count_true(u), attr_dirty),
            "changed_original_dirty_cells": count_true(cd),
            "unchanged_original_dirty_cells": count_true(ud),
            "changed_but_still_wrong_dirty_cells": count_true(ww),
            "repair_changed_cells_total": count_true(rvd),
            "harmed_clean_cells": count_true(hc),
            "harm_rate": safe_rate(count_true(hc), attr_clean),
            "untouched_clean_cells": count_true(tc),
            "final_wrong_cells_vs_clean": count_true(rvc),
            "final_wrong_rate_vs_clean": safe_rate(count_true(rvc), len(dirty_df)),
            "net_wrong_cell_reduction": int(attr_dirty - count_true(rvc)),
        }
        corr = count_true(f & rvd)
        row['correct_repair_changes'] = corr
        row['repair_precision'] = safe_rate(corr, count_true(rvd))
        row['repair_recall'] = safe_rate(corr, attr_dirty)
        ap, ar = row['repair_precision'], row['repair_recall']
        row['repair_f1'] = 2 * ap * ar / (ap + ar) if ap + ar else 0.0
        row.update(
            pairwise_metrics(
                "dirty_vs_clean", dirty[[col]], clean[[col]], original_dirty[[col]]
            )
        )
        row.update(
            pairwise_metrics(
                "repaired_vs_clean", repaired[[col]], clean[[col]], original_dirty[[col]]
            )
        )
        row.update(
            pairwise_metrics(
                "repaired_vs_dirty", repaired[[col]], dirty[[col]], original_dirty[[col]]
            )
        )
        per_attr_rows.append(row)

    masks = {
        "original_dirty": original_dirty,
        "original_clean": original_clean,
        "fixed_dirty": fixed_dirty,
        "unresolved_dirty": unresolved_dirty,
        "changed_dirty": changed_dirty,
        "unchanged_dirty": unchanged_dirty,
        "changed_but_still_wrong": changed_but_still_wrong,
        "harmed_clean": harmed_clean,
        "repair_changed": repaired_vs_dirty_diff,
    }

    return summary, pd.DataFrame(per_attr_rows), masks


def build_cell_details(clean_df, dirty_df, repaired_df, compare_cols, masks, key_cols):
    """Create compact cell-level details for originally dirty and/or changed cells."""
    rows = []
    relevant = masks["original_dirty"] | masks["repair_changed"]

    for col in compare_cols:
        idxs = list(relevant.index[relevant[col]])
        for i in idxs:
            row = {"row_index": int(i), "attribute": col}
            for key in key_cols:
                row[key] = dirty_df.iloc[i][key]
            row.update(
                {
                    "clean_value": clean_df.iloc[i][col],
                    "dirty_value": dirty_df.iloc[i][col],
                    "repaired_value": repaired_df.iloc[i][col],
                    "originally_dirty": bool(masks["original_dirty"].iloc[i][col]),
                    "repair_changed_cell": bool(masks["repair_changed"].iloc[i][col]),
                    "fixed_dirty_cell": bool(masks["fixed_dirty"].iloc[i][col]),
                    "unresolved_dirty_cell": bool(masks["unresolved_dirty"].iloc[i][col]),
                    "changed_but_still_wrong": bool(masks["changed_but_still_wrong"].iloc[i][col]),
                    "harmed_clean_cell": bool(masks["harmed_clean"].iloc[i][col]),
                }
            )
            rows.append(row)
    return pd.DataFrame(rows)


def candidate_tid_key(value, args):
    if args.entity_col:
        return hc_norm(value)
    # Pandas/SQLAlchemy may expose integer row IDs as numpy.int64, float64 or
    # strings like '0.0'. All should map to the same original zero-based row.
    try:
        numeric = float(value)
        integer = int(numeric)
        if not np.isfinite(numeric) or integer != numeric:
            raise ValueError
        return integer
    except (TypeError, ValueError, OverflowError):
        raise ValueError('Invalid HoloClean numeric _tid_: {!r}'.format(value))


def aux_table_rows(df, table_name, fields):
    """Yield auxiliary-table fields whether stored as columns or named index levels.

    HoloClean's dataset.generate_aux_table_sql(..., index_attrs=...) calls
    Table.create_df_index, which moves _tid_ and attribute into a MultiIndex
    for pos_values. Avoid reset_index(), which copies a potentially large
    post-pruning candidate table.
    """
    if df is None:
        raise RuntimeError('Missing HoloClean auxiliary table {}'.format(table_name))
    arrays = []
    for field in fields:
        if field in df.columns:
            arrays.append(df[field].values)
        elif field in df.index.names:
            arrays.append(df.index.get_level_values(field).values)
        else:
            raise RuntimeError('HoloClean {} missing required field {} '
                               '(columns={}, index_names={})'.format(
                                   table_name, field, list(df.columns), list(df.index.names)))
    return zip(*arrays)


def compute_candidate_report(dirty_df, clean_df, compare_cols, args, detected_df,
                             pos_values_df, row_ids):
    """Candidates are final post-pruning HoloClean pos_values, not all unique values."""
    cols = ['row_index', 'entity_id', 'attribute', 'originally_erroneous',
            'clean_value', 'dirty_value', 'candidate_count', 'candidates_json',
            'true_value_in_candidates']
    if detected_df is None:
        return pd.DataFrame(columns=cols), {'detected_cells_total': 0,
            'detected_erroneous_cells': 0, 'detected_clean_cells': 0,
            'erroneous_cells_with_true_candidate': 0,
            'candidate_coverage_all_erroneous_cells': 0.0,
            'candidate_coverage_detected_erroneous_cells': 0.0,
            'detected_erroneous_cell_rate': 0.0, 'mean_candidates_per_detected_cell': 0.0}
    index_map = {candidate_tid_key(key, args): i for i, key in enumerate(row_ids)}
    # Candidate rows preserve HoloClean's order, including the optional val_id.
    # Key fields may be named MultiIndex levels (not ordinary columns).
    candidates = defaultdict(list)
    detected_keys = {
        (candidate_tid_key(tid, args), str(attr))
        for tid, attr in aux_table_rows(detected_df, 'dk_cells', ('_tid_', 'attribute'))
    }
    for tid, attr, value in aux_table_rows(pos_values_df, 'pos_values', ('_tid_', 'attribute', 'rv_val')):
        key = (candidate_tid_key(tid, args), str(attr))
        if key in detected_keys:
            candidates[key].append(from_hc_value(value))
    original_dirty = canonicalize_frame(clean_df, compare_cols, args.null_token,
                                       args.strip_strings, args.case_insensitive).ne(
                    canonicalize_frame(dirty_df, compare_cols, args.null_token,
                                       args.strip_strings, args.case_insensitive))
    original_wrong = count_true(original_dirty)
    rows = []
    seen = set()
    for tid, attr in aux_table_rows(detected_df, 'dk_cells', ('_tid_', 'attribute')):
        attr = str(attr)
        key = (candidate_tid_key(tid, args), attr)
        if key in seen:
            continue
        seen.add(key)
        if key[0] not in index_map or attr not in dirty_df.columns:
            raise ValueError('Cannot map detected cell to dirty CSV: {}'.format(key))
        i = index_map[key[0]]
        options = candidates.get(key, [])
        # Dedup in canonical value space; preserve HoloClean domain order.
        dedup = []
        unique = set()
        for value in options:
            canonical = canonical_scalar(value, args)
            if canonical not in unique:
                unique.add(canonical)
                dedup.append(value)
        eligible = attr in compare_cols
        is_error = bool(original_dirty.at[i, attr]) if eligible else None
        target = canonical_scalar(clean_df.at[i, attr], args) if eligible else None
        covered = (target in unique) if eligible else None
        rows.append({
            'row_index': i, 'entity_id': dirty_df.at[i, args.entity_col] if args.entity_col else tid,
            'attribute': attr, 'originally_erroneous': is_error,
            'clean_value': clean_df.at[i, attr], 'dirty_value': dirty_df.at[i, attr],
            'candidate_count': len(dedup), 'candidates_json': json.dumps(dedup, ensure_ascii=False),
            'true_value_in_candidates': covered,
        })
    result = pd.DataFrame(rows, columns=cols)
    wrong_detected = sum(x['originally_erroneous'] is True for x in rows)
    hit = sum(x['originally_erroneous'] is True and x['true_value_in_candidates'] is True for x in rows)
    good_detected = sum(x['originally_erroneous'] is False for x in rows)
    stats = {
        'detected_cells_total': len(rows),
        'detected_erroneous_cells': wrong_detected,
        'detected_clean_cells': good_detected,
        'erroneous_cells_with_true_candidate': hit,
        'detected_erroneous_cell_rate': safe_rate(wrong_detected, original_wrong),
        'candidate_coverage_all_erroneous_cells': safe_rate(hit, original_wrong),
        'candidate_coverage_detected_erroneous_cells': safe_rate(hit, wrong_detected),
        'mean_candidates_per_detected_cell': safe_rate(sum(row['candidate_count'] for row in rows), len(rows)),
    }
    return result, stats


def null_marker(token, case_insensitive=False):
    marker = '\x00__HC_NULL__' + str(token) + '\x00'
    return marker.lower() if case_insensitive else marker


def canonical_scalar(value, args):
    if pd.isnull(value) or str(value) == '_nan_':
        return null_marker(args.null_token, args.case_insensitive)
    text = str(value)
    if args.strip_strings:
        text = text.strip()
    if args.case_insensitive:
        text = text.lower()
    return text


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def nonsecret_config(args, compare_cols, status, timings, dc_count, port):
    return {
        'version': VERSION, 'status': status, 'clean': os.path.abspath(args.clean),
        'dirty': os.path.abspath(args.dirty), 'constraints': os.path.abspath(args.constraints),
        'constraint_count': dc_count, 'compare_cols': compare_cols,
        'key_cols': parse_csv_list(args.key_cols), 'ignore_cols': parse_csv_list(args.ignore_cols),
        'detectors': parse_csv_list(args.detectors),
        'featurizers': selected_featurizer_names(args),
        'featurizer_weights': {n: getattr(args, n + '_weight') for n in ('init','occur','freq','constraint')},
        'seed': args.seed, 'noise_level': args.noise_level, 'noise_seed': args.noise_seed,
        'experiment_id': args.experiment_id, 'source_label': args.source_label,
        'epochs': args.epochs, 'learning_rate': args.learning_rate,
        'weight_decay': args.weight_decay, 'batch_size': args.batch_size,
        'domain_thresh_1': args.domain_thresh_1, 'domain_thresh_2': args.domain_thresh_2,
        'weak_label_thresh': args.weak_label_thresh, 'max_domain': args.max_domain,
        'cor_strength': args.cor_strength, 'nb_cor_strength': args.nb_cor_strength,
        'feature_norm': bool(args.feature_norm), 'weight_norm': bool(args.weight_norm),
        'db_host': args.db_host, 'db_port': port, 'db_name': args.db_name,
        'db_user': args.db_user, 'dataset_name': args.dataset_name,
        'comparison_mode': 'holoclean_normalized' if args.strip_strings and args.case_insensitive else 'custom',
        'strip_strings': args.strip_strings, 'case_insensitive': args.case_insensitive,
        'timings_seconds': timings,
    }


def write_json(path, value):
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False, default=str)


def run(args):
    full_start = time.perf_counter()
    if not args.db_pwd:
        raise ValueError("Set HC_DB_PASSWORD or pass --db-pwd.")
    root = add_repo_to_path(args.repo_root)
    port = check_db_port(args)
    dest = os.path.abspath(args.out)
    log(args, 1, 'Reading input files and validating clean/dirty alignment...')
    t = time.perf_counter()
    clean_input = read_csv_as_strings(args.clean, args.na_values)
    dirty_input = read_csv_as_strings(args.dirty, args.na_values)
    key_cols = parse_csv_list(args.key_cols)
    clean_aligned = align_clean_to_dirty(clean_input, dirty_input, key_cols)
    dirty_aligned = dirty_input.reset_index(drop=True)
    compare_cols = choose_compare_columns(args, dirty_aligned)
    dc_lines = read_dc_lines(args.constraints)
    if not dc_lines:
        raise ValueError('Constraint file has no usable denial constraints')
    if args.entity_col and args.entity_col not in dirty_aligned.columns:
        raise ValueError('--entity-col is not present in dirty CSV')
    timings = {'input_read_validation_seconds': round(time.perf_counter() - t, 6)}
    log(args, 1, '{} rows, {} evaluated attributes, {} DCs, db port {}'.format(
        len(dirty_aligned), len(compare_cols), len(dc_lines), port))

    # Inputs and metadata are prepared before touching an existing output.
    t = time.perf_counter()
    provenance = input_provenance(args, root)
    timings['provenance_seconds'] = round(time.perf_counter() - t, 6)
    summary = None
    with staged_output_dir(dest, args.override) as stage:
        status, raw_internal, repaired_internal, detected, pos_values, hc_times = run_holoclean(args, port)
        timings.update(hc_times)
        t = time.perf_counter()
        if status == 'no_detected_errors':
            repaired = dirty_aligned.copy()
            inferred_changes = pd.DataFrame(False, index=range(len(dirty_aligned)), columns=dirty_aligned.columns)
            missing_cols = []
            row_ids = list(range(len(dirty_aligned))) if not args.entity_col else [hc_norm(x) for x in dirty_aligned[args.entity_col]]
        else:
            repaired, inferred_changes, missing_cols, row_ids = restore_repaired_to_original(
                dirty_aligned, raw_internal, repaired_internal, args)
        timings['output_restoration_seconds'] = round(time.perf_counter() - t, 6)
        if repaired.shape != dirty_aligned.shape or list(repaired.columns) != list(dirty_aligned.columns):
            raise RuntimeError('Repaired dataframe does not preserve dirty input schema and row count')
        t = time.perf_counter()
        summary, per_attr, masks = evaluate_repair(
            clean_aligned, dirty_aligned, repaired, compare_cols, args)
        timings['quality_evaluation_seconds'] = round(time.perf_counter() - t, 6)
        t = time.perf_counter()
        candidate_df, candidate_metrics = compute_candidate_report(
            dirty_aligned, clean_aligned, compare_cols, args, detected, pos_values, row_ids)
        timings['candidate_analysis_seconds'] = round(time.perf_counter() - t, 6)
        summary.update(candidate_metrics)
        summary['candidate_coverage_all_erroneous_cells_percent'] = round(
            100.0 * summary['candidate_coverage_all_erroneous_cells'], 4)
        summary['candidate_coverage_detected_erroneous_cells_percent'] = round(
            100.0 * summary['candidate_coverage_detected_erroneous_cells'], 4)
        summary['status'] = status
        summary['constraint_count'] = len(dc_lines)
        summary['comparison_mode'] = 'holoclean_normalized' if args.strip_strings and args.case_insensitive else 'custom'
        summary['restored_all_null_columns'] = ','.join(missing_cols)
        summary['featurizers'] = ','.join(selected_featurizer_names(args))
        summary['seed'] = args.seed
        summary['noise_level'] = args.noise_level
        summary['noise_seed'] = args.noise_seed
        summary['experiment_id'] = args.experiment_id
        # Precision and recall are set to 0 when their denominators are zero; the
        # corresponding counts make that distinction visible.
        write_start = time.perf_counter()
        repaired.to_csv(os.path.join(stage, 'repaired.csv'), index=False)
        candidate_df.to_csv(os.path.join(stage, 'detected_candidates.csv'), index=False)
        per_attr.to_csv(os.path.join(stage, 'per_attribute.csv'), index=False)
        if args.save_cell_details:
            build_cell_details(clean_aligned, dirty_aligned, repaired, compare_cols,
                               masks, key_cols).to_csv(os.path.join(stage, 'cell_details.csv'), index=False)
        timings['output_write_seconds_before_metadata'] = round(time.perf_counter() - write_start, 6)
        # Total runtime is wrapper wall time up to final output production.
        timings['total_runtime_seconds'] = round(time.perf_counter() - full_start, 6)
        summary['repair_seconds'] = timings['holoclean_total_seconds']
        summary['total_runtime_seconds'] = timings['total_runtime_seconds']
        selected_summary = [
            'status','experiment_id','noise_level','noise_seed',
            'rows','attributes_compared','constraint_count','seed',
            'original_dirty_cells','detected_cells_total','detected_erroneous_cells',
            'erroneous_cells_with_true_candidate','candidate_coverage_all_erroneous_cells',
            'candidate_coverage_detected_erroneous_cells',
            'candidate_coverage_all_erroneous_cells_percent',
            'candidate_coverage_detected_erroneous_cells_percent',
            'repair_changed_cells_total',
            'correct_repair_changes','repair_precision','repair_recall','repair_f1',
            'fixed_dirty_cells','unresolved_dirty_cells','harmed_clean_cells','harm_rate',
            'final_wrong_cells_vs_clean','net_wrong_cell_reduction',
            'repair_seconds','total_runtime_seconds','comparison_mode','restored_all_null_columns'
        ]
        pd.DataFrame([{k: summary.get(k) for k in selected_summary}]).to_csv(
            os.path.join(stage, 'summary.csv'), index=False)
        pd.DataFrame([{'phase': k, 'seconds': v} for k, v in sorted(timings.items())]).to_csv(
            os.path.join(stage, 'runtime.csv'), index=False)
        config = nonsecret_config(args, compare_cols, status, timings, len(dc_lines), port)
        write_json(os.path.join(stage, 'metrics.json'), {
            'config': config, 'summary': summary,
            'per_attribute': per_attr.to_dict(orient='records'),
            'candidate_metrics': candidate_metrics,
        })
        provenance['finished_at_utc'] = utc_now()
        provenance['output_sha256'] = {
            name: file_sha256(os.path.join(stage, name))
            for name in ('repaired.csv','detected_candidates.csv','summary.csv','per_attribute.csv','runtime.csv')
        }
        provenance['run_config_without_secrets'] = config
        write_json(os.path.join(stage, 'metadata.json'), provenance)
        # Check written outputs before allowing transactional promotion.
        if len(pd.read_csv(os.path.join(stage, 'repaired.csv'), dtype=str)) != len(dirty_aligned):
            raise RuntimeError('Repaired CSV row-count verification failed')
    print('\n=== HoloClean repair evaluation v{} ==='.format(VERSION))
    for name in ('status', 'original_dirty_cells', 'detected_cells_total',
                 'erroneous_cells_with_true_candidate', 'candidate_coverage_all_erroneous_cells',
                 'candidate_coverage_detected_erroneous_cells', 'repair_precision',
                 'repair_recall', 'repair_f1', 'harmed_clean_cells',
                 'net_wrong_cell_reduction', 'repair_seconds', 'total_runtime_seconds'):
        print('  {}: {}'.format(name, summary.get(name)))
    print('  Outputs: {}'.format(dest))
    return summary

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description=(
            "Repair a dirty CSV with HoloClean denial constraints, save the repaired CSV "
            "in the dirty input's original shape, and evaluate it against a clean CSV."
        )
    )
    p.add_argument("--version", action="version", version="%(prog)s {}".format(VERSION))

    # Required experiment inputs.
    p.add_argument("--clean", required=True, help="Clean / ground-truth CSV.")
    p.add_argument("--dirty", required=True, help="Dirty CSV to repair.")
    p.add_argument(
        "--constraints",
        required=True,
        help="HoloClean-format denial-constraint text file, one DC per line.",
    )
    p.add_argument(
        "--out",
        default="holoclean_repair_eval",
        help="Output directory (default: holoclean_repair_eval).",
    )
    p.add_argument("--override", action="store_true", help="Replace an existing non-empty --out directory.")
    p.add_argument('--experiment-id', default='', help='Optional provenance label for this experiment.')
    p.add_argument('--noise-level', default=None, help='Optional provenance label for injected noise level (not used by repair).')
    p.add_argument('--noise-seed', type=int, default=None, help='Optional noise-injection seed (separate from HoloClean model --seed).')
    p.add_argument('--source-label', default='', help='Optional human-readable label for manually supplied HoloClean code.')
    p.add_argument(
        "--repo-root",
        default=None,
        help="HoloClean repository root containing holoclean.py. Default: current directory.",
    )
    p.add_argument(
        "--dataset-name",
        default="repair_eval",
        help="Internal HoloClean/PostgreSQL dataset name (default: repair_eval).",
    )

    # Alignment / evaluation controls.
    p.add_argument(
        "--key-cols",
        default="",
        help=(
            "Comma-separated stable row-key columns used to align clean to dirty. "
            "Default: row order. Key columns are excluded from metric columns by default."
        ),
    )
    p.add_argument(
        "--compare-cols",
        default="",
        help="Comma-separated columns to evaluate. Default: all non-ignored, non-key dirty columns.",
    )
    p.add_argument(
        "--ignore-cols",
        default="_tid_",
        help="Comma-separated columns excluded from evaluation (default: _tid_).",
    )
    p.add_argument("--null-token", default="<NULL>", help="Canonical null token used only for comparisons.")
    p.add_argument('--strict-comparison', action='store_true',
                   help='Evaluate exact input strings instead of HoloClean-normalized (strip/lower) strings.')
    p.add_argument('--strip-strings', action='store_true', default=True,
                   help='Compare whitespace-normalized strings (default on).')
    p.add_argument('--no-strip-strings', dest='strip_strings', action='store_false',
                   help='Do not trim whitespace when comparing values.')
    p.add_argument('--case-insensitive', action='store_true', default=True,
                   help='Compare case-insensitively (default on).')
    p.add_argument('--case-sensitive', dest='case_insensitive', action='store_false',
                   help='Compare values case-sensitively.')
    p.add_argument(
        "--save-cell-details",
        action="store_true",
        help="Also save cell_details.csv for originally dirty and/or repair-changed cells.",
    )

    # HoloClean input / error detection.
    p.add_argument("--na-values", default=None, help="Optional HoloClean/pandas NA token.")
    p.add_argument("--entity-col", default=None, help="Optional HoloClean entity column.")
    p.add_argument("--src-col", default=None, help="Optional HoloClean source column.")
    p.add_argument(
        "--detectors",
        default="violation",
        help="Comma-separated detectors: violation,null. Default: violation.",
    )

    # Featurizers and their weights.
    p.add_argument(
        "--featurizers",
        default="init,occur,freq,constraint",
        help=(
            "Comma-separated repair featurizers. Options: init,occur,freq,constraint. "
            "Default: all four."
        ),
    )
    p.add_argument(
        "--init-weight",
        type=float,
        default=1.0,
        help="InitAttrFeaturizer weight (fixed/non-learnable in public HoloClean). Default: 1.0.",
    )
    p.add_argument(
        "--occur-weight",
        type=float,
        default=1.0,
        help="OccurAttrFeaturizer initial model weight. Default: 1.0.",
    )
    p.add_argument(
        "--freq-weight",
        type=float,
        default=1.0,
        help="FreqFeaturizer initial model weight. Default: 1.0.",
    )
    p.add_argument(
        "--constraint-weight",
        type=float,
        default=1.0,
        help="ConstraintFeaturizer initial model weight. Default: 1.0.",
    )

    # HoloClean database/session settings.
    p.add_argument("--db-user", default="holocleanuser")
    p.add_argument("--db-pwd", default=os.environ.get("HC_DB_PASSWORD"))
    p.add_argument("--db-name", default="holo")
    p.add_argument("--db-host", default="localhost")
    p.add_argument(
        "--db-port",
        type=int,
        default=None,
        help="DB port used via the PGPORT environment variable read by patched dbengine.py.",
    )
    p.add_argument("--threads", type=int, default=1)
    p.add_argument("--timeout", type=int, default=180000)
    p.add_argument("--seed", type=int, default=45)

    # HoloClean model/domain settings (matching the public example / v4 wrapper defaults).
    p.add_argument("--epochs", type=int, default=10)
    p.add_argument("--learning-rate", type=float, default=0.001)
    p.add_argument("--weight-decay", type=float, default=0.01)
    p.add_argument("--batch-size", type=int, default=1)
    p.add_argument("--weak-label-thresh", type=float, default=0.99)
    p.add_argument("--domain-thresh-1", type=float, default=0.0)
    p.add_argument("--domain-thresh-2", type=float, default=0.0)
    p.add_argument("--max-domain", type=int, default=10000)
    p.add_argument("--cor-strength", type=float, default=0.6)
    p.add_argument("--nb-cor-strength", type=float, default=0.8)
    p.add_argument("--feature-norm", action="store_true", default=False)
    p.add_argument("--weight-norm", action="store_true", default=False)
    p.add_argument("--print-fw", action="store_true", help="Ask HoloClean to print learned feature weights.")

    p.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Increase progress verbosity; may be repeated (-vv/-vvv).",
    )

    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.strict_comparison:
        args.strip_strings = False
        args.case_insensitive = False
    run(args)


if __name__ == "__main__":
    main()
