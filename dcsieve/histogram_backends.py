"""Exact, run-local evidence backends for the DC ranking pipeline.

All counts use ordered distinct tuple indices. No files or persistent caches.
The sparse global backend scans upper-triangular tiles and counts both
orientations. The indexed backend computes same-column equality/inequality
supports by grouping, and counts ordered predicates on weighted signatures
inside groups. Unsupported or expensive indexed cases use shared global
evidence (not an approximate answer).
"""
from __future__ import annotations

import math
import time
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from itertools import combinations
import multiprocessing

import numpy as np
import pandas as pd

from . import rank_core as core
from .comparison import ORDER_OPS, uses_numeric_order

BACKENDS = ("per_dc", "global_evidence", "indexed_evidence")
OPS = {"==": np.equal, "!=": np.not_equal, "<": np.less,
       "<=": np.less_equal, ">": np.greater, ">=": np.greater_equal}


def canonical_set(dcs):
    return dict(core.canonical_dc(dc) for dc in dcs)


def swapped_predicate(p):
    def swap(o):
        return core.Operand("column", "t1" if o.alias == "t0" else "t0", o.column) if o.kind == "column" else o
    return core.normalize_predicate(core.Predicate(p.op, swap(p.left), swap(p.right), p.text), {"t0": 0, "t1": 1})


class EncodedPairs:
    """Integer coding for text, retaining baseline numeric and missing semantics."""
    def __init__(self, evaluator, dcs):
        self.n = evaluator.n
        self.ordering_modes = evaluator.ordering_modes
        self.numbers = evaluator.numbers
        self.raw = {}
        # A common sorted text dictionary preserves cross-column lexicographic
        # comparisons, and raw string equality (e.g. '1' != '1.0').
        columns = sorted(evaluator.values)
        constants = sorted({str(o.value) for dc in dcs for p in dc.predicates
                            for o in (p.left, p.right) if o.kind == "constant" and o.value is not None})
        pieces = [evaluator.values[c] for c in columns] + [np.asarray(constants, dtype=object)]
        unique, inverse = np.unique(np.concatenate(pieces), return_inverse=True)
        for j, c in enumerate(columns):
            codes = inverse[j*self.n:(j+1)*self.n].astype(np.int64, copy=True)
            codes[evaluator.missing[c]] = -1
            self.raw[c] = codes
        self.constants = dict(zip(constants, map(int, inverse[len(columns)*self.n:])))
        self.ordered_codes = {}
        for c, mode in self.ordering_modes.items():
            if mode == "string":
                self.ordered_codes[c] = self.raw[c]
            else:
                vals = self.numbers[c]
                valid = ~np.isnan(vals) & ~evaluator.missing[c]
                arr = np.full(self.n, -1, dtype=np.int64)
                arr[valid] = np.unique(vals[valid], return_inverse=True)[1]
                self.ordered_codes[c] = arr

    def mask(self, p, lo, hi, left, right):
        numeric = uses_numeric_order(p, self.ordering_modes)
        def operand(o):
            if o.kind == "constant":
                if numeric:
                    try:
                        v = float(o.value)
                    except (ValueError, TypeError):
                        v = float("nan")
                    return v, not np.isnan(v)
                return (self.constants[str(o.value)] if o.value is not None else -1), o.value is not None
            v = self.numbers[o.column] if numeric else self.raw[o.column]
            v = v[lo:hi, None] if o.alias == "t0" else v[None, left:right]
            valid = ~np.isnan(v) if numeric else v >= 0
            # Numeric missing values from the source are NaNs; raw string
            # missingness is also explicitly checked to match PairEvaluator.
            if numeric:
                r = self.raw[o.column]
                r = r[lo:hi, None] if o.alias == "t0" else r[None, left:right]
                valid &= r >= 0
            return v, valid
        a, av = operand(p.left)
        b, bv = operand(p.right)
        with np.errstate(invalid="ignore", over="ignore"):
            return OPS[p.op](a, b) & av & bv


class EvidenceLimit(RuntimeError):
    pass


def _accumulate(counter, bits, width, limit):
    if width <= 16:
        counts = np.bincount(bits.ravel().astype(np.int64), minlength=1 << width)
        keys = np.flatnonzero(counts)
        vals = counts[keys]
    else:
        keys, vals = np.unique(bits.ravel(), return_counts=True)
    counter.update({int(k): int(v) for k, v in zip(keys, vals)})
    if len(counter) > limit:
        raise EvidenceLimit("observed evidence pattern limit exceeded")


def _scan(encoded, predicates, starts, tile, limit):
    width = len(predicates)
    entries = {}
    for i, (key, pred) in enumerate(predicates):
        # Evaluate each necessary predicate once per unordered tile. Swapping
        # the whole tuple assignment produces the opposite orientation.
        entries.setdefault(key, [pred, 0, 0])[1] |= 1 << i
        reverse_key, reverse = swapped_predicate(pred)
        entries.setdefault(reverse_key, [reverse, 0, 0])[2] |= 1 << i
    dtype = np.uint32 if width <= 32 else np.uint64
    out = Counter()
    n = encoded.n
    for lo in starts:
        hi = min(lo + tile, n)
        for left in range(lo, n, tile):
            right = min(left + tile, n)
            shape = (hi-lo, right-left)
            forward = np.zeros(shape, dtype=dtype)
            backward = np.zeros(shape, dtype=dtype)
            for pred, f, b in entries.values():
                mask = encoded.mask(pred, lo, hi, left, right).astype(dtype, copy=False)
                if f:
                    forward |= mask * dtype(f)
                if b:
                    backward |= mask * dtype(b)
            if lo == left:
                # Exclude only identical tuple indices, not duplicate rows.
                tri = np.triu_indices(hi-lo, 1)
                forward, backward = forward[tri], backward[tri]
            _accumulate(out, forward, width, limit)
            _accumulate(out, backward, width, limit)
    return out


_SCAN = None


def _scan_init(encoded, predicates, tile, limit):
    global _SCAN
    _SCAN = (encoded, predicates, tile, limit)


def _scan_worker(starts):
    encoded, predicates, tile, limit = _SCAN
    return _scan(encoded, predicates, starts, tile, limit)


def _global_count(encoded, predicates, args, limit):
    tile = max(1, math.isqrt(args.max_pair_cells))
    starts = list(range(0, encoded.n, tile))
    workers = min(args.workers, len(starts))
    parts = [starts[i::workers] for i in range(workers)]
    if workers == 1:
        out = _scan(encoded, predicates, starts, tile, limit)
    else:
        out = Counter()
        if args.workers_type == "multiprocessing":
            with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                                     initializer=_scan_init, initargs=(encoded, predicates, tile, limit)) as pool:
                for partial in pool.map(_scan_worker, parts):
                    out.update(partial)
                    if len(out) > limit:
                        raise EvidenceLimit("merged evidence pattern limit exceeded")
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for future in [pool.submit(_scan, encoded, predicates, p, tile, limit) for p in parts]:
                    out.update(future.result())
                    if len(out) > limit:
                        raise EvidenceLimit("merged evidence pattern limit exceeded")
    if sum(out.values()) != encoded.n*(encoded.n-1):
        raise AssertionError("Global evidence lost ordered distinct pairs")
    keys = sorted(out)
    return np.asarray(keys, dtype=np.uint64), np.asarray([out[k] for k in keys], dtype=np.int64)


class GlobalEvidence:
    """One sparse evidence histogram per bounded predicate-union group."""
    def __init__(self, encoded, canonical, args, stats):
        self.groups = []
        self.locations = {}
        pending, union = [], set()
        # Greedy deterministic grouping. Usually the entire predicate union
        # fits; very wide inputs are split to keep packed masks bounded.
        def flush():
            if pending:
                self._build(encoded, pending, args, stats)
        for key, dc in sorted(canonical.items(), key=lambda kv: (-len(kv[0]), kv[0])):
            new = union | set(key)
            # A single DC may exceed the grouping target; it is never truncated.
            if pending and len(new) > args.evidence_max_predicates:
                flush()
                pending, union = [], set()
            pending.append((key, dc))
            union.update(key)
        flush()

    def _build(self, encoded, members, args, stats):
        predicates = sorted({core.predicate_key(p): p for _, dc in members for p in dc.predicates}.items())
        limit = args.evidence_max_patterns
        # An individual DC has an already bounded dense histogram in the
        # original ranker; allow that many patterns for a singleton group.
        if len(members) == 1:
            limit = max(limit, 1 << len(predicates))
        started = time.perf_counter()
        stats["global_evidence_scan_attempts"] += 1
        try:
            codes, counts = _global_count(encoded, predicates, args, limit)
        except EvidenceLimit:
            stats["global_evidence_split_retries"] += 1
            stats["global_evidence_scan_seconds"] += time.perf_counter() - started
            if len(members) == 1:
                raise
            mid = len(members)//2
            core.LOG.warning("Evidence pattern limit exceeded; splitting %d DCs into two exact groups", len(members))
            self._build(encoded, members[:mid], args, stats)
            self._build(encoded, members[mid:], args, stats)
            return
        stats["global_evidence_scan_seconds"] += time.perf_counter() - started
        stats["global_evidence_groups"] += 1
        stats["global_evidence_patterns"] += len(codes)
        stats["global_evidence_predicates_sum"] += len(predicates)
        group_id = len(self.groups)
        self.groups.append((codes, counts))
        positions = {key: i for i, (key, _) in enumerate(predicates)}
        for key, _ in members:
            self.locations[key] = (group_id, tuple(positions[p] for p in key))
        core.LOG.info("Global evidence group %d: %d DCs, %d predicates, %d patterns (%.3fs)",
                      group_id+1, len(members), len(predicates), len(codes), time.perf_counter()-started)

    def histogram(self, key):
        group, positions = self.locations[key]
        codes, counts = self.groups[group]
        projected = np.zeros(len(codes), dtype=np.int64)
        for i, pos in enumerate(positions):
            projected |= (((codes >> np.uint64(pos)) & np.uint64(1)).astype(np.int64) << i)
        result = np.zeros(1 << len(key), dtype=np.int64)
        np.add.at(result, projected, counts)  # integer weights, no float rounding
        return result


def _same_column_binary(p):
    return (p.left.kind == p.right.kind == "column" and p.left.alias == "t0" and
            p.right.alias == "t1" and p.left.column == p.right.column)


def indexed_eligible(encoded, dc, args, cardinalities):
    if not all(_same_column_binary(p) for p in dc.predicates):
        return False
    eq = [p for p in dc.predicates if p.op not in ORDER_OPS]
    ordered = [p for p in dc.predicates if p.op in ORDER_OPS]
    if len(eq) > args.indexed_max_equality_predicates:
        return False
    cols = tuple(sorted({p.left.column for p in ordered}))
    if not cols:
        return True
    if cols not in cardinalities:
        matrix = np.column_stack([encoded.ordered_codes[c] for c in cols])
        cardinalities[cols] = len(np.unique(matrix, axis=0))
    # Upper bound on weighted comparisons per equality-group calculation;
    # large signatures are better handled by the shared scan.
    return cardinalities[cols] <= args.indexed_max_signatures


class IndexedEvidence:
    """Run-/worker-local grouped support histograms, with exact inversion.

    For each subset of equality predicates, IQ is expanded as valid minus EQ;
    counts are grouped by required equality columns. The remaining ordered
    predicates are counted on weighted distinct signatures inside each group.
    A superset Möbius transform recovers the exact Boolean truth histogram.
    """
    def __init__(self, encoded, args):
        self.encoded = encoded
        self.args = args
        self.cache = OrderedDict()
        self.bytes = 0
        self.limit = args.cache_mb * 1024 * 1024
        self.stats = Counter()
        self.has_missing = {c: bool((v < 0).any()) for c, v in encoded.raw.items()}

    def _base(self, valid_cols, equal_cols, ordered):
        valid_cols = tuple(sorted(c for c in valid_cols if self.has_missing[c]))
        equal_cols = tuple(sorted(equal_cols))
        key = (valid_cols, equal_cols, tuple(core.predicate_key(p) for p in ordered))
        if key in self.cache:
            self.cache.move_to_end(key)
            self.stats["indexed_group_cache_hits"] += 1
            return self.cache[key]
        start = time.perf_counter()
        raw = self.encoded.raw
        keep = np.ones(self.encoded.n, dtype=bool)
        for c in valid_cols:
            keep &= raw[c] >= 0
        n = int(keep.sum())
        result = np.zeros(1 << len(ordered), dtype=np.int64)
        if n >= 2:
            cols = tuple(sorted({p.left.column for p in ordered}))
            arrays = [raw[c][keep] for c in equal_cols] + [self.encoded.ordered_codes[c][keep] for c in cols]
            if not arrays:
                result[0] = n*(n-1)
            else:
                signatures, weights = np.unique(np.column_stack(arrays), axis=0, return_counts=True)
                weights = weights.astype(np.int64, copy=False)
                if not ordered:
                    result[0] = np.sum(weights*(weights-1), dtype=np.int64)
                else:
                    e = len(equal_cols)
                    breaks = np.flatnonzero(np.any(signatures[1:, :e] != signatures[:-1, :e], axis=1))+1 if e else np.empty(0, dtype=np.int64)
                    starts = np.r_[0, breaks].astype(np.int64)
                    sizes = np.diff(np.r_[starts, len(weights)]).astype(np.int64)
                    # For groups with only one signature, count all distinct
                    # physical tuple pairs without expanding the group.
                    ends = np.cumsum(sizes*sizes, dtype=np.int64)
                    begin = np.r_[0, ends[:-1]]
                    positions = {c: e+i for i, c in enumerate(cols)}
                    max_cells = max(1, self.args.max_pair_cells)
                    for offset in range(0, int(ends[-1]), max_cells):
                        ids = np.arange(offset, min(offset+max_cells, int(ends[-1])), dtype=np.int64)
                        groups = np.searchsorted(ends, ids, side="right")
                        local = ids-begin[groups]
                        left = starts[groups]+local//sizes[groups]
                        right = starts[groups]+local%sizes[groups]
                        multiplicity = weights[left]*weights[right] - np.where(left==right, weights[left], 0)
                        bits = np.zeros(len(ids), dtype=np.int64)
                        for j, p in enumerate(ordered):
                            slot = positions[p.left.column]
                            a, b = signatures[left, slot], signatures[right, slot]
                            bits |= ((OPS[p.op](a, b) & (a >= 0) & (b >= 0)).astype(np.int64) << j)
                        np.add.at(result, bits, multiplicity)
                    self.stats["indexed_signature_pairs"] += int(ends[-1])
        self.stats["indexed_group_computations"] += 1
        self.stats["indexed_group_compute_seconds"] += time.perf_counter()-start
        # Account for Python key overhead as well as arrays (conservative).
        size = result.nbytes + 512 + 128*(len(valid_cols)+len(equal_cols)+len(ordered))
        if size <= self.limit:
            self.cache[key] = result
            self.bytes += size
            while self.bytes > self.limit or len(self.cache) > self.args.support_cache_entries:
                old, val = self.cache.popitem(last=False)
                self.bytes -= val.nbytes+512+128*sum(map(len, old))
                self.stats["indexed_group_cache_evictions"] += 1
        return result

    def histogram(self, dc):
        eq_pos = [i for i,p in enumerate(dc.predicates) if p.op not in ORDER_OPS]
        order_pos = [i for i,p in enumerate(dc.predicates) if p.op in ORDER_OPS]
        eq = [dc.predicates[i] for i in eq_pos]
        ordered = [dc.predicates[i] for i in order_pos]
        supports = np.zeros((1 << len(eq), 1 << len(ordered)), dtype=np.int64)
        for mask in range(len(supports)):
            equal, unequal = set(), set()
            for i,p in enumerate(eq):
                if mask & (1 << i):
                    (equal if p.op == "==" else unequal).add(p.left.column)
            if equal & unequal:
                continue
            valid = equal | unequal
            iq = sorted(unequal)
            for size in range(len(iq)+1):
                for extra in combinations(iq, size):
                    base = self._base(valid, equal | set(extra), ordered)
                    # Alternating partial sums can exceed int64 only for
                    # astronomically large data; normal pair counts are int64.
                    if size % 2:
                        supports[mask] -= base
                    else:
                        supports[mask] += base
        for i in range(len(eq)):
            width = 1 << i
            matrix = supports.reshape(-1, 2*width, supports.shape[1])
            matrix[:, :width, :] -= matrix[:, width:, :]
        if np.any(supports < 0):
            raise AssertionError("Indexed evidence produced a negative truth count")
        result = np.zeros(1 << len(dc.predicates), dtype=np.int64)
        eq_codes = np.arange(supports.shape[0], dtype=np.int64)
        ord_codes = np.arange(supports.shape[1], dtype=np.int64)
        dest_eq = np.zeros_like(eq_codes)
        dest_ord = np.zeros_like(ord_codes)
        for i,p in enumerate(eq_pos):
            dest_eq |= ((eq_codes >> i)&1) << p
        for i,p in enumerate(order_pos):
            dest_ord |= ((ord_codes >> i)&1) << p
        result[(dest_eq[:,None] | dest_ord[None,:]).ravel()] = supports.ravel()
        return result


class EvidenceEvaluator:
    """Adapter for existing score/cache code; one instance per scoring worker."""
    def __init__(self, encoded, shared, indexed_keys, args):
        self.n = encoded.n
        self.block_rows = min(args.block_rows, max(1,args.max_pair_cells//self.n))
        self.shared = shared
        self.indexed_keys = indexed_keys
        self.indexed = IndexedEvidence(encoded, args) if indexed_keys else None
        self.stats = Counter()

    def source(self, dc):
        key = tuple(core.predicate_key(p) for p in dc.predicates)
        return "indexed_evidence" if key in self.indexed_keys else "global_evidence"

    def histogram(self, dc, progress_seconds=None, label=None):
        key = tuple(core.predicate_key(p) for p in dc.predicates)
        started = time.perf_counter()
        if key in self.indexed_keys:
            hist = self.indexed.histogram(dc)
            mode = "indexed_evidence"
        else:
            hist = self.shared.histogram(key)
            mode = "global_evidence"
        if int(hist.sum()) != self.n*(self.n-1) or np.any(hist < 0):
            raise AssertionError("Evidence histogram lost ordered distinct pairs")
        self.stats[mode+"_histograms"] += 1
        self.stats[mode+"_histogram_seconds"] += time.perf_counter()-started
        return hist

    def histograms_batch(self, dcs, workers=1, progress_seconds=None):
        # Index cache is local to this worker. Shared evidence is immutable.
        # Avoid nested parallelism: scoring workers already parallelize DCs.
        return [self.histogram(dc) for dc in dcs]

    def get_stats(self):
        result = Counter(self.stats)
        if self.indexed:
            result.update(self.indexed.stats)
        return result


def prepare(frame, dcs, args, ordering_modes):
    """Build all shared scan evidence once, before dividing DC scoring work."""
    stats = Counter()
    start = time.perf_counter()
    canonical = canonical_set(dcs)
    normalized = list(canonical.values())
    evaluator = core.PairEvaluator(frame, normalized, args.block_rows, args.max_pair_cells,
                                   args.order_mode, ordering_modes=ordering_modes)
    encoded = EncodedPairs(evaluator, normalized)
    indexed_keys = set()
    if args.histogram_backend == "indexed_evidence":
        cardinalities = {}
        indexed_keys = {key for key,dc in canonical.items() if indexed_eligible(encoded, dc, args, cardinalities)}
        stats["indexed_eligible_dcs"] = len(indexed_keys)
        stats["indexed_fallback_dcs"] = len(canonical)-len(indexed_keys)
        core.LOG.info("Indexed evidence: %d unique DCs indexed, %d use shared exact scan",
                      len(indexed_keys), len(canonical)-len(indexed_keys))
    scan = {key:dc for key,dc in canonical.items() if key not in indexed_keys}
    stats["evidence_prepare_seconds"] = time.perf_counter()-start
    shared = GlobalEvidence(encoded, scan, args, stats)
    return encoded, shared, indexed_keys, stats
