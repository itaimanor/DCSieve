#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Posterior scoring, tuple-pair evidence and bounded caches for two-tuple DCs."""
from __future__ import print_function

import argparse
import ast
import csv
import hashlib
import logging
import math
import os
import re
import sys
import time
from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, RLock

import numpy as np
import pandas as pd

from .comparison import ORDER_OPS, uses_numeric_order

LOG = logging.getLogger("dc-rank")


def configure_logging(verbosity):
    """Configure this CLI logger directly (including under an existing root logger).

    Python 3.7's logging.basicConfig is a no-op when another framework has
    already installed root handlers. A dedicated handler also avoids duplicate
    records from propagation, while ensuring that -vv and -vvv show [DEBUG].
    """
    level = (logging.DEBUG if verbosity >= 2 else
             logging.INFO if verbosity >= 1 else logging.WARNING)
    for handler in LOG.handlers[:]:
        LOG.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    handler.setLevel(level)
    LOG.addHandler(handler)
    LOG.setLevel(level)
    LOG.propagate = False
    LOG.debug("Debug logging enabled (%s); verbosity=%d", logging.getLevelName(level), verbosity)


class ProgressReporter:
    """Time-throttled, thread-safe updates for long-running inner loops.

    Report an occasional percentage while a single expensive scan or stage is
    running. Never log individual tuple-pair blocks or predicate operations.
    Updates are DEBUG-only and time-throttled.
    """

    def __init__(self, label, total, interval):
        self.label = label
        self.total = max(1, total)
        self.interval = interval
        self.done = 0
        self.started = time.perf_counter()
        self.last_logged = self.started
        self.lock = Lock()

    def advance(self, count=1):
        now = time.perf_counter()
        with self.lock:
            self.done += count
            if now - self.last_logged < self.interval or self.done >= self.total:
                return
            self.last_logged = now
            done = min(self.done, self.total)
            elapsed = now - self.started
        rate = done / max(elapsed, 1e-9)
        remaining = (self.total - done) / max(rate, 1e-9)
        LOG.debug("%s: %.0f%% complete, elapsed %.1fs, ~%.1fs remaining",
                  self.label, 100.0 * done / self.total, elapsed, remaining)
OPS = {
    "EQ": "==", "EQUAL": "==", "=": "==", "==": "==",
    "IQ": "!=", "NE": "!=", "NEQ": "!=", "UNEQ": "!=",
    "UNEQUAL": "!=", "NOTEQ": "!=", "!=": "!=", "<>": "!=",
    "LT": "<", "LESS": "<", "<": "<",
    "LTE": "<=", "LE": "<=", "LEQ": "<=", "LESS_EQUAL": "<=", "<=": "<=",
    "GT": ">", "GREATER": ">", ">": ">",
    "GTE": ">=", "GE": ">=", "GEQ": ">=", "GREATER_EQUAL": ">=", ">=": ">=",
}
HEADER_SUFFIX = re.compile(
    r"\s*(?:\((?:string|str|integer|int|long|double|float|number|numeric|date|datetime|bool|boolean)\)|"
    r"\s+(?:string|str|integer|int|long|double|float|number|numeric|date|datetime|bool|boolean))\s*$",
    re.I,
)


@dataclass(frozen=True)
class Operand:
    kind: str
    alias: str = None
    column: str = None
    value: object = None


@dataclass(frozen=True)
class Predicate:
    op: str
    left: Operand
    right: Operand
    text: str


@dataclass(frozen=True)
class DC:
    id: int
    line: int
    original: str
    predicates: tuple
    sides: dict


def split_top(text, separator):
    parts, last, depth, quote, escaped = [], 0, 0, None, False
    for i, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == separator and depth == 0:
            parts.append(text[last:i].strip())
            last = i + 1
    parts.append(text[last:].strip())
    return [part for part in parts if part]


def parse_operand(source):
    value = source.strip()
    match = re.match(r"^([A-Za-z_]\w*)\.(.+)$", value)
    if match:
        col = match.group(2).strip().strip("`")
        if len(col) >= 2 and col[0] == col[-1] and col[0] in "\"'":
            col = col[1:-1]
        return Operand("column", match.group(1), col)
    if value.casefold() in ("null", "none", "nan"):
        return Operand("constant", value=None)
    if value.casefold() in ("true", "false"):
        return Operand("constant", value=(value.casefold() == "true"))
    try:
        parsed = ast.literal_eval(value)
    except (ValueError, SyntaxError, TypeError):
        raise ValueError("Invalid operand: {!r}".format(value))
    return Operand("constant", value=parsed)


def operand_text(operand):
    if operand.kind == "column":
        return "{}.{}".format(operand.alias, operand.column)
    return repr(operand.value)


def parse_predicate(source):
    named = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*\((.*)\)\s*", source)
    if named and named.group(1).upper() in OPS:
        op = OPS[named.group(1).upper()]
        operands = split_top(named.group(2), ",")
        if len(operands) != 2:
            raise ValueError("Expected two arguments in {}".format(source))
        left, right = map(parse_operand, operands)
    else:
        match = re.fullmatch(r"\s*(.+?)\s*(<=|>=|!=|<>|==|=|<|>)\s*(.+?)\s*", source)
        if match is None:
            raise ValueError("Cannot parse predicate: {!r}".format(source))
        op = OPS[match.group(2)]
        left = parse_operand(match.group(1))
        right = parse_operand(match.group(3))
    return Predicate(op, left, right, "{} {} {}".format(operand_text(left), op, operand_text(right)))


def natural_alias(alias):
    match = re.match(r"^(.*?)(\d+)$", alias)
    return (match.group(1), int(match.group(2)), alias) if match else (alias, -1, alias)


def parse_dc(source, dc_id, line_number):
    body = source.strip().rstrip(";")
    if (body.startswith("!(") or body.startswith("¬(")) and body.endswith(")"):
        body = body[2:-1]
    elif re.match(r"^NOT\s*\(", body, re.I) and body.endswith(")"):
        body = body[body.index("(") + 1:-1]
    fields = split_top(body, "&")
    if len(fields) == 1:
        fields = split_top(body, "^")
    predicates, declared = [], []
    for field in fields:
        if re.fullmatch(r"[A-Za-z_]\w*", field):
            if field not in declared:
                declared.append(field)
        else:
            predicates.append(parse_predicate(field))
    if not predicates:
        raise ValueError("No predicates")
    used = {o.alias for p in predicates for o in (p.left, p.right) if o.kind == "column"}
    aliases = sorted(used, key=natural_alias)
    if len(aliases) == 1 and len(declared) == 2:
        aliases = [x for x in declared if x in used] + [x for x in declared if x not in used]
    elif not aliases and len(declared) == 2:
        aliases = declared
    if len(aliases) != 2:
        raise ValueError("Expected two tuple aliases; got {}".format(aliases))
    if set(declared) - set(aliases):
        raise ValueError("Declared tuple aliases do not match referenced aliases")
    return DC(dc_id, line_number, source.strip(), tuple(predicates),
              {aliases[0]: 0, aliases[1]: 1})


def load_constraints(path):
    result, errors = [], []
    # A binary/incorrectly encoded DC file is rejected rather than silently misread.
    with open(str(path), "r", encoding="utf-8-sig") as stream:
        for line_number, line in enumerate(stream, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                continue
            try:
                result.append(parse_dc(stripped, len(result) + 1, line_number))
            except Exception as exc:
                errors.append("line {}: {}: {}".format(line_number, exc, stripped[:120]))
    if errors:
        raise ValueError("Unparseable constraint(s): " + " | ".join(errors[:5]) +
                         (" | ..." if len(errors) > 5 else ""))
    if not result:
        raise ValueError("File contains no DCs")
    return result


def resolve_columns(dcs, columns):
    lookup, ambiguous = {}, set()
    for col in columns:
        key = HEADER_SUFFIX.sub("", str(col)).strip().casefold()
        if key in lookup and lookup[key] != col:
            ambiguous.add(key)
        lookup[key] = col

    def resolve_operand(operand):
        if operand.kind != "column":
            return operand
        name = operand.column
        pieces = name.split(".")
        candidates = [name] + [".".join(pieces[i:]) for i in range(1, len(pieces))]
        actual = next((col for col in columns if col in candidates), None)
        if actual is None:
            for candidate in candidates:
                key = HEADER_SUFFIX.sub("", candidate).strip().casefold()
                if key in lookup and key not in ambiguous:
                    actual = lookup[key]
                    break
        if actual is None:
            raise ValueError("Missing or ambiguous data column {!r}".format(name))
        return Operand("column", operand.alias, actual)

    resolved = []
    for dc in dcs:
        predicates = []
        for pred in dc.predicates:
            a, b = resolve_operand(pred.left), resolve_operand(pred.right)
            predicates.append(Predicate(pred.op, a, b,
                                        "{} {} {}".format(operand_text(a), pred.op, operand_text(b))))
        resolved.append(DC(dc.id, dc.line, dc.original, tuple(predicates), dc.sides))
    return resolved


# Normalize the *whole* DC, not individual tuple axes: exchanging the two
# aliases for just one predicate would change correlations between predicates.
_REVERSE_OP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}


def operand_key(operand, sides):
    if operand.kind == "column":
        return ("column", str(sides[operand.alias]), operand.column)
    return ("constant", type(operand.value).__name__, repr(operand.value))


def normalize_predicate(pred, sides):
    left, right, operator = pred.left, pred.right, pred.op
    if operand_key(left, sides) > operand_key(right, sides):
        left, right = right, left
        operator = _REVERSE_OP[operator]
    key = (operator, operand_key(left, sides), operand_key(right, sides))
    return key, Predicate(operator, left, right,
                          "{} {} {}".format(operand_text(left), operator, operand_text(right)))


def canonical_dc(dc):
    """Canonicalize alias names, a GLOBAL tuple swap, predicate order and operands.

    Equal/unequal operand swapping and order-inversion are exact. Duplicate
    predicates are retained: predicate-position scores depend on the number of predicates.
    """
    alternatives = []
    for swapped in (False, True):
        sides = {name: (slot ^ int(swapped)) for name, slot in dc.sides.items()}
        predicates = []
        for p in dc.predicates:
            def normalized_operand(o):
                return Operand("column", "t{}".format(sides[o.alias]), o.column) \
                    if o.kind == "column" else o
            q = Predicate(p.op, normalized_operand(p.left), normalized_operand(p.right), p.text)
            predicates.append(normalize_predicate(q, {"t0": 0, "t1": 1}))
        predicates.sort(key=lambda item: item[0])
        key = tuple(x[0] for x in predicates)
        alternatives.append((key, tuple(x[1] for x in predicates)))
    key, predicates = min(alternatives, key=lambda x: x[0])
    return key, DC(dc.id, dc.line, dc.original, predicates, {"t0": 0, "t1": 1})


def predicate_key(predicate):
    return normalize_predicate(predicate, {"t0": 0, "t1": 1})[0]


def stable_seed(*parts):
    raw = repr(parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:4], "little")


def seed_for(base_seed, dc, *parts):
    # Canonical DCs are given a stable predicate order before scoring.
    return stable_seed(base_seed, tuple(predicate_key(p) for p in dc.predicates), parts)


def is_submultiset(small, large):
    """Predicate signatures are already lexicographically sorted."""
    i = j = 0
    while i < len(small) and j < len(large):
        if small[i] == large[j]:
            i += 1
            j += 1
        elif small[i] > large[j]:
            j += 1
        else:
            return False
    return i == len(small)


class RankingCache:
    """Shared run-scoped, bounded caches; all results tied to one sampled dataset.

    Exact histograms allow superset-to-subset projection, avoiding any additional
    dataset scan. Predicate-set supports and count-based MC values are memoized.
    Thread-safe 'single-flight' MC futures prevent duplicate Monte Carlo work.
    """
    def __init__(self, args, total_pairs):
        self.args = args
        self.total_pairs = total_pairs
        self.histograms = OrderedDict()
        # Inverted index avoids searching every histogram for subset coverage.
        self.hist_by_predicate = {}
        self.hist_bytes = 0
        self.hist_limit = int(args.cache_mb * 1024 * 1024)
        self.supports = OrderedDict()
        self.support_limit = args.support_cache_entries
        self.posterior = OrderedDict()
        self.posterior_limit = args.posterior_cache_entries
        self.lock = RLock()
        self.stats = Counter()

    def put_histogram(self, key, hist):
        started = time.perf_counter()
        try:
            if hist.nbytes > self.hist_limit or not self.hist_limit:
                with self.lock:
                    self.stats["histogram_store_skips"] += 1
                return
            with self.lock:
                if key in self.histograms:
                    self.hist_bytes -= self.histograms.pop(key).nbytes
                else:
                    for p in set(key):
                        self.hist_by_predicate.setdefault(p, set()).add(key)
                self.histograms[key] = hist
                self.hist_bytes += hist.nbytes
                self.stats["histogram_stores"] += 1
                while self.hist_bytes > self.hist_limit:
                    old_key, old = self.histograms.popitem(last=False)
                    self.hist_bytes -= old.nbytes
                    self.stats["histogram_evictions"] += 1
                    for p in set(old_key):
                        bucket = self.hist_by_predicate[p]
                        bucket.remove(old_key)
                        if not bucket:
                            del self.hist_by_predicate[p]
        finally:
            with self.lock:
                self.stats["cache_histogram_store_seconds"] += time.perf_counter() - started

    def has_histogram_cover(self, key):
        """Fast indexed coverage check without allocating a projected histogram."""
        started = time.perf_counter()
        try:
            with self.lock:
                if key in self.histograms:
                    self.stats["histogram_cover_hits"] += 1
                    return True
                buckets = [self.hist_by_predicate.get(p) for p in set(key)]
                if not buckets or any(not bucket for bucket in buckets):
                    self.stats["histogram_cover_misses"] += 1
                    return False
                found = any(len(other) >= len(key) and is_submultiset(key, other)
                            for other in min(buckets, key=len))
                self.stats["histogram_cover_hits" if found else "histogram_cover_misses"] += 1
                return found
        finally:
            with self.lock:
                self.stats["cache_histogram_cover_lookup_seconds"] += time.perf_counter() - started

    def projected_histogram(self, key):
        started = time.perf_counter()
        parent = None
        try:
            with self.lock:
                if key in self.histograms:
                    hist = self.histograms[key]
                    self.histograms.move_to_end(key)
                    self.stats["histogram_projections"] += 1
                    self.stats["histogram_exact_hits"] += 1
                    return hist.copy()
                predset = set(key)
                if not predset:
                    self.stats["histogram_lookup_misses"] += 1
                    return None
                buckets = [self.hist_by_predicate.get(p, set()) for p in predset]
                if any(not bucket for bucket in buckets):
                    self.stats["histogram_lookup_misses"] += 1
                    return None
                candidates = min(buckets, key=len)
                parent = min((other for other in candidates if len(other) >= len(key)
                              and is_submultiset(key, other)),
                             key=len, default=None)
                if parent is None:
                    self.stats["histogram_lookup_misses"] += 1
                    return None
                hist = self.histograms[parent]
                self.histograms.move_to_end(parent)
                self.stats["histogram_projections"] += 1
                self.stats["histogram_parent_hits"] += 1
            projection_started = time.perf_counter()
            try:
                retained = set()
                j = 0
                for i, pred in enumerate(parent):
                    if j < len(key) and pred == key[j]:
                        retained.add(i)
                        j += 1
                result = hist
                for i in range(len(parent) - 1, -1, -1):
                    if i not in retained:
                        result = result.reshape(-1, 2, 1 << i).sum(axis=1).ravel()
                return result
            finally:
                with self.lock:
                    self.stats["cache_histogram_projection_compute_seconds"] += time.perf_counter() - projection_started
        finally:
            with self.lock:
                # Inclusive of projection computation: report separately, do not add them.
                self.stats["cache_histogram_retrieval_inclusive_seconds"] += time.perf_counter() - started

    def support(self, keys):
        started = time.perf_counter()
        try:
            key = frozenset(keys)
            if not key:
                return self.total_pairs
            with self.lock:
                result = self.supports.get(key)
                if result is not None:
                    self.supports.move_to_end(key)
                    self.stats["support_hits"] += 1
                else:
                    self.stats["support_misses"] += 1
                return result
        finally:
            with self.lock:
                self.stats["cache_support_lookup_seconds"] += time.perf_counter() - started

    def remember_support(self, keys, value):
        started = time.perf_counter()
        try:
            if not self.support_limit:
                return
            key = frozenset(keys)
            if not key:
                return
            with self.lock:
                if key in self.supports:
                    self.supports.move_to_end(key)
                    self.stats["support_store_duplicates"] += 1
                    return
                self.supports[key] = int(value)
                self.stats["support_stores"] += 1
                while len(self.supports) > self.support_limit:
                    self.supports.popitem(last=False)
                    self.stats["support_evictions"] += 1
        finally:
            with self.lock:
                self.stats["cache_support_store_seconds"] += time.perf_counter() - started

    def remember_basic(self, key, joint, marginals, rests):
        self.remember_support(key, joint)
        for i, pred in enumerate(key):
            self.remember_support((pred,), marginals[i])
            self.remember_support(key[:i] + key[i + 1:], rests[i])

    def remember_all_supports(self, key, supports):
        # Avoid an exponential Python-object cache for 20-predicate DCs.
        if len(key) > self.args.max_cached_subset_predicates:
            return
        for mask in range(1, len(supports)):
            self.remember_support((p for i, p in enumerate(key) if mask & (1 << i)), supports[mask])

    def cached_basic(self, key):
        started = time.perf_counter()
        full = self.support(key)
        if full is None:
            with self.lock:
                self.stats["cache_basic_support_attempt_inclusive_seconds"] += time.perf_counter() - started
            return None
        singles = [self.support((p,)) for p in key]
        rests = [self.support(key[:i] + key[i + 1:]) for i in range(len(key))]
        if any(x is None for x in singles + rests):
            with self.lock:
                self.stats["cache_basic_support_attempt_inclusive_seconds"] += time.perf_counter() - started
            return None
        with self.lock:
            self.stats["basic_support_reuses"] += 1
            self.stats["cache_basic_support_attempt_inclusive_seconds"] += time.perf_counter() - started
        return self.total_pairs, full, singles, rests

    def cached_full_supports(self, key):
        started = time.perf_counter()
        if len(key) > self.args.max_cached_subset_predicates:
            with self.lock:
                self.stats["cache_full_support_attempt_inclusive_seconds"] += time.perf_counter() - started
            return None
        size = 1 << len(key)
        values = np.zeros(size, dtype=np.int64)
        for mask in range(size):
            value = self.support(p for i, p in enumerate(key) if mask & (1 << i))
            if value is None:
                with self.lock:
                    self.stats["cache_full_support_attempt_inclusive_seconds"] += time.perf_counter() - started
                return None
            values[mask] = value
        with self.lock:
            self.stats["full_support_reuses"] += 1
            self.stats["cache_full_support_attempt_inclusive_seconds"] += time.perf_counter() - started
        return values

    def posterior_value(self, signature, compute):
        lookup_started = time.perf_counter()
        with self.lock:
            future = self.posterior.get(signature)
            if future is None:
                future = Future()
                self.posterior[signature] = future
                owner = True
                self.stats["posterior_misses"] += 1
            else:
                self.posterior.move_to_end(signature)
                self.stats["posterior_hits"] += 1
                owner = False
            self.stats["cache_posterior_lookup_seconds"] += time.perf_counter() - lookup_started
        if owner:
            compute_started = time.perf_counter()
            try:
                result = compute()
            except BaseException as exc:
                with self.lock:
                    self.stats["cache_posterior_compute_seconds"] += time.perf_counter() - compute_started
                future.set_exception(exc)
                with self.lock:
                    self.posterior.pop(signature, None)
                raise
            with self.lock:
                self.stats["cache_posterior_compute_seconds"] += time.perf_counter() - compute_started
            future.set_result(result)
            eviction_started = time.perf_counter()
            with self.lock:
                while len(self.posterior) > self.posterior_limit:
                    old_key, old_future = self.posterior.popitem(last=False)
                    self.stats["posterior_evictions"] += 1
                    if not old_future.done():
                        self.posterior[old_key] = old_future
                        break
                self.stats["cache_posterior_eviction_seconds"] += time.perf_counter() - eviction_started
            return result
        wait_started = time.perf_counter()
        try:
            return future.result()
        finally:
            with self.lock:
                self.stats["cache_posterior_hit_wait_seconds"] += time.perf_counter() - wait_started




def symbol_succinctness(dc):
    """Syntactic succinctness: 4 / distinct symbol count, capped at 1.
    """
    aliases, columns, operators, constants = set(), set(), set(), set()
    for predicate in dc.predicates:
        operators.add(predicate.op)
        for operand in (predicate.left, predicate.right):
            if operand.kind == "column":
                aliases.add(operand.alias)
                columns.add(operand.column)
            else:
                constants.add(repr(operand.value))
    length = len(aliases) + len(columns) + len(operators) + len(constants)
    return min(1.0, 4.0 / length) if length else float("nan")


def load_dataset(path, encoding, delimiter):
    encodings = [encoding] if encoding != "auto" else ["utf-8-sig", "utf-8", "cp1252", "latin1"]
    for name in encodings:
        try:
            # 'NA' is a possible real string value; only an empty field is missing.
            return pd.read_csv(str(path), dtype=str, encoding=name, sep=delimiter,
                               keep_default_na=False, na_values=[""]), name
        except UnicodeDecodeError:
            if name == encodings[-1]:
                raise
    raise ValueError("Dataset encoding could not be detected")


def infer_ordering_modes(data, dcs):
    """Choose a stable mode per connected component of compared columns.

    An ordering comparison uses numeric ordering only when *every* data value
    in its comparison-connected component is numeric and no string constant
    requires string semantics. Otherwise, use lexicographic ordering for the
    component. Equality predicates themselves still use original CSV strings.
    """
    parent = {}
    ordered = set()
    string_constant_columns = set()

    def root(name):
        parent.setdefault(name, name)
        if parent[name] != name:
            parent[name] = root(parent[name])
        return parent[name]

    def union(a, b):
        ra, rb = root(a), root(b)
        if ra != rb:
            parent[rb] = ra

    for dc in dcs:
        for pred in dc.predicates:
            cols = [o.column for o in (pred.left, pred.right) if o.kind == "column"]
            for col in cols:
                root(col)
            if len(cols) == 2:
                union(cols[0], cols[1])
            if pred.op in ORDER_OPS:
                ordered.update(cols)
            if any(o.kind == "constant" and isinstance(o.value, str)
                   for o in (pred.left, pred.right)):
                string_constant_columns.update(cols)

    members = {}
    for col in parent:
        members.setdefault(root(col), []).append(col)
    # Numeric compatibility uses the entire supplied dataframe, not one tuple
    # pair. Treat missing data as missing; a nonmissing nonnumeric value forces
    # lexicographic comparison for its connected component.
    compatible = {}
    for col in parent:
        numeric = pd.to_numeric(data[col], errors="coerce")
        compatible[col] = bool((data[col].isna() | numeric.notna()).all())

    forced = {root(col) for col in string_constant_columns}
    result = {}
    for col in ordered:
        component = root(col)
        all_numeric = all(compatible[c] for c in members[component])
        result[col] = ("numeric" if all_numeric and component not in forced
                       else "string")
    return result


class PairEvaluator:
    """Count distinct ordered pairs: text equality, inferred ordering, missing=false."""

    def __init__(self, data, dcs, block_rows, max_pair_cells, order_mode, ordering_modes=None):
        self.n = len(data)
        self.block_rows = min(block_rows, max(1, max_pair_cells // self.n))
        self.order_mode = order_mode
        used, ordered = set(), set()
        for dc in dcs:
            for pred in dc.predicates:
                for operand in (pred.left, pred.right):
                    if operand.kind == "column":
                        used.add(operand.column)
                        if pred.op in ORDER_OPS:
                            ordered.add(operand.column)
        self.values = {col: data[col].fillna("").to_numpy(copy=True) for col in used}
        self.missing = {col: data[col].isna().to_numpy(dtype=bool) for col in used}
        self.numbers, self.numeric_compatible = {}, {}
        for col in ordered:
            numeric = pd.to_numeric(data[col], errors="coerce")
            self.numbers[col] = numeric.to_numpy(dtype=float)
            self.numeric_compatible[col] = bool((data[col].isna() | numeric.notna()).all())
            if order_mode == "numeric" and not self.numeric_compatible[col]:
                raise ValueError(
                    "Ordered column {!r} contains nonnumeric nonmissing values; "
                    "use --order-mode auto for column-wise fallback or "
                    "--order-mode string for global lexicographic ordering".format(col))

        if order_mode == "auto":
            self.ordering_modes = (infer_ordering_modes(data, dcs) if ordering_modes is None
                                   else {col: ordering_modes[col] for col in ordered})
            for col in sorted(self.ordering_modes):
                LOG.info("Auto ordering: column %r -> %s", col, self.ordering_modes[col])
        elif order_mode in ("numeric", "string"):
            self.ordering_modes = {col: order_mode for col in ordered}
        else:
            raise ValueError("Unknown --order-mode: {!r}".format(order_mode))

    def predicate_mask(self, predicate, dc, start, stop):
        shape = (stop - start, self.n)
        numeric = uses_numeric_order(predicate, self.ordering_modes)

        def value_and_missing(operand):
            if operand.kind == "constant":
                if numeric:
                    try:
                        value = float(operand.value)
                    except (ValueError, TypeError):
                        value = float("nan")
                    return value, bool(pd.isna(value))
                return (str(operand.value) if operand.value is not None else ""), operand.value is None
            array = self.numbers[operand.column] if numeric else self.values[operand.column]
            missing = (self.missing[operand.column] | pd.isna(array)) if numeric else self.missing[operand.column]
            if dc.sides[operand.alias] == 0:
                return array[start:stop, None], missing[start:stop, None]
            return array[None, :], missing[None, :]

        left, left_missing = value_and_missing(predicate.left)
        right, right_missing = value_and_missing(predicate.right)
        with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
            op_func = {"==": np.equal, "!=": np.not_equal,
                       "<": np.less, "<=": np.less_equal,
                       ">": np.greater, ">=": np.greater_equal}[predicate.op]
            result = np.broadcast_to(np.asarray(op_func(left, right), dtype=bool), shape)
        missing = (np.broadcast_to(np.asarray(left_missing, dtype=bool), shape) |
                   np.broadcast_to(np.asarray(right_missing, dtype=bool), shape))
        return result & ~missing

    def histograms_batch(self, dcs, workers=1, progress_seconds=None):
        """Count DCs jointly; predicate masks are shared within each pair block.

        Worker threads operate on disjoint left-tuple blocks; their histograms
        are merged without race conditions. Pair masks never persist across
        blocks, keeping memory bounded even for very large sampled datasets.
        """
        if not dcs:
            return []
        lengths = [1 << len(dc.predicates) for dc in dcs]
        identities = [[predicate_key(p) for p in dc.predicates] for dc in dcs]
        starts = list(range(0, self.n, self.block_rows))
        progress = (ProgressReporter("Tuple-pair scan", len(starts), progress_seconds)
                    if progress_seconds is not None else None)

        def count_blocks(block_starts):
            result = [np.zeros(size, dtype=np.int64) for size in lengths]
            reported = 0
            for completed, start in enumerate(block_starts, 1):
                stop = min(self.n, start + self.block_rows)
                masks = {}
                for dc, keys in zip(dcs, identities):
                    for pred, key in zip(dc.predicates, keys):
                        if key not in masks:
                            masks[key] = self.predicate_mask(pred, dc, start, stop)
                for index, keys in enumerate(identities):
                    dtype = np.uint32 if len(keys) <= 32 else np.uint64
                    bits = np.zeros((stop - start, self.n), dtype=dtype)
                    for i, key in enumerate(keys):
                        bits |= masks[key].astype(dtype) << i
                    counts = np.bincount(bits.ravel().astype(np.int64), minlength=lengths[index])
                    diagonal = bits[np.arange(stop - start),
                                    np.arange(start, stop)].astype(np.int64)
                    counts -= np.bincount(diagonal, minlength=lengths[index])
                    result[index] += counts
                if progress is not None and completed - reported >= 8:
                    progress.advance(completed - reported)
                    reported = completed
            if progress is not None and len(block_starts) > reported:
                progress.advance(len(block_starts) - reported)
            return result

        if workers > 1 and len(starts) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(starts))) as pool:
                futures = [pool.submit(count_blocks, starts[i::workers])
                           for i in range(min(workers, len(starts)))]
                result = [np.zeros(size, dtype=np.int64) for size in lengths]
                for future in futures:
                    for target, partial in zip(result, future.result()):
                        target += partial
        else:
            result = count_blocks(starts)
        expected = self.n * (self.n - 1)
        if any(int(h.sum()) != expected for h in result):
            raise AssertionError("Batch histogram lost ordered tuple pairs")
        return result

    def histogram(self, dc, progress_seconds=None, label="Tuple-pair scan"):
        """H[m] counts exact truth masks."""
        k = len(dc.predicates)
        dtype = np.uint32 if k <= 32 else np.uint64
        histogram = np.zeros(1 << k, dtype=np.int64)
        nblocks = (self.n + self.block_rows - 1) // self.block_rows
        progress = (ProgressReporter(label, nblocks, progress_seconds)
                    if progress_seconds is not None else None)
        reported = 0
        for completed, start in enumerate(range(0, self.n, self.block_rows), 1):
            stop = min(self.n, start + self.block_rows)
            bits = np.zeros((stop - start, self.n), dtype=dtype)
            for index, pred in enumerate(dc.predicates):
                bits |= self.predicate_mask(pred, dc, start, stop).astype(dtype) << index
            valid = np.ones(bits.shape, dtype=bool)
            local = np.arange(stop - start)
            valid[local, start + local] = False
            histogram += np.bincount(bits[valid].astype(np.int64), minlength=1 << k)
            if progress is not None and completed - reported >= 8:
                progress.advance(completed - reported)
                reported = completed
        if progress is not None and nblocks > reported:
            progress.advance(nblocks - reported)
        if int(histogram.sum()) != self.n * (self.n - 1):
            raise AssertionError("Histogram lost ordered tuple pairs")
        return histogram


def basic_from_histogram(histogram, k):
    """Find singleton supports and leave-one-out supports WITHOUT zeta transform."""
    full = (1 << k) - 1
    joint = int(histogram[full])
    marginals, rests = [], []
    for i in range(k):
        width = 1 << i
        marginal = int(histogram.reshape(-1, 2 * width)[:, width:].sum())
        marginals.append(marginal)
        # To satisfy every predicate but i, either all are true or only i is false.
        rests.append(joint + int(histogram[full ^ (1 << i)]))
    return int(histogram.sum()), joint, marginals, rests


def subset_supports(histogram, k):
    """Superset zeta transform N[A]=sum_{m superset A}H[m]."""
    supports = histogram.copy()
    for i in range(k):
        width = 1 << i
        matrix = supports.reshape(-1, 2 * width)
        matrix[:, :width] += matrix[:, width:]
    return supports


def clip_score(value):
    if not math.isfinite(value):
        return 0.0
    return min(1.0, max(0.0, float(value)))


def posterior_ratio(counts, args, cache):
    """Deterministic shared MC result for a coherent three-Beta comparison.

    Identical sufficient statistics yield identical posterior estimates and can
    share one draw sequence even when used in different DCs or PC/SR measures.
    """
    if min(counts) < 0:
        raise ValueError("Invalid posterior contingency-table counts")
    signature = ("ratio",) + tuple(int(x) for x in counts)

    def calculate():
        rng = np.random.RandomState(stable_seed(args.seed, signature))
        a, b = args.prior_alpha, args.prior_beta
        r = rng.beta(counts[0] + a, counts[1] + b, size=args.posterior_samples)
        q = rng.beta(counts[2] + a, counts[3] + b, size=args.posterior_samples)
        s = rng.beta(counts[4] + a, counts[5] + b, size=args.posterior_samples)
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            ratios = q / (r * q + (1.0 - r) * s)
        finite = ratios[np.isfinite(ratios)]
        if not len(finite):
            raise ArithmeticError("No finite posterior ratio samples")
        return clip_score(1.0 - float(np.quantile(finite, 1.0 - args.alpha)))

    return cache.posterior_value(signature, calculate) if cache else calculate()


def posterior_suppression(total, outcome, context, joint, args, seed, cache=None):
    outside_success = outcome - joint
    outside_total = total - context
    counts = (context, outside_total, joint, context - joint,
              outside_success, outside_total - outside_success)
    return posterior_ratio(counts, args, cache)


def posterior_nested(full_context, reduced_context, joint, reduced_joint, args, seed, cache=None):
    r_success = full_context
    r_failure = reduced_context - full_context
    q_success = joint
    q_failure = full_context - joint
    s_success = reduced_joint - joint
    s_failure = r_failure - s_success
    return posterior_ratio((r_success, r_failure, q_success, q_failure,
                            s_success, s_failure), args, cache)


def score_confidence(joint, rests, args, dc, cache=None):
    """1 - Q_(1-alpha)(max_i q_i). Sorted contexts enable cross-DC reuse."""
    contexts = tuple(sorted(int(x) for x in rests))
    signature = ("confidence", int(joint), contexts)

    def calculate():
        rng = np.random.RandomState(stable_seed(args.seed, signature))
        max_draws = np.zeros(args.posterior_samples, dtype=float)
        for context in contexts:
            posterior = rng.beta(joint + args.prior_alpha,
                                 context - joint + args.prior_beta,
                                 size=args.posterior_samples)
            np.maximum(max_draws, posterior, out=max_draws)
        return clip_score(1.0 - float(np.quantile(max_draws, 1.0 - args.alpha)))

    return cache.posterior_value(signature, calculate) if cache else calculate()


def score_cs(total, joint, marginals, rests, args, dc, cache=None):
    terms = []
    for i in range(len(rests)):
        terms.append(posterior_suppression(
            total, marginals[i], rests[i], joint, args,
            None, cache))
    return min(terms), terms


def score_pc(supports, total, args, dc, cs_terms, cache=None, progress=None):
    """Minimum over UNORDERED nontrivial splits, both directions."""
    k = len(dc.predicates)
    full = (1 << k) - 1
    best = 1.0
    completed = 0
    reported = 0
    for a in range(1, full):
        b = full ^ a
        if a >= b:
            continue
        if a & (a - 1) == 0:
            ab = cs_terms[a.bit_length() - 1]
        else:
            ab = posterior_suppression(total, int(supports[a]), int(supports[b]),
                                       int(supports[full]), args,
                                       None, cache)
        if b & (b - 1) == 0:
            ba = cs_terms[b.bit_length() - 1]
        else:
            ba = posterior_suppression(total, int(supports[b]), int(supports[a]),
                                       int(supports[full]), args,
                                       None, cache)
        best = min(best, ab, ba)
        completed += 1
        if progress is not None and completed - reported >= 64:
            progress.advance(completed - reported)
            reported = completed
        if best == 0.0:
            break
    if progress is not None and completed > reported:
        progress.advance(completed - reported)
    return best


def score_sr(supports, args, dc, cs_terms, cache=None, progress=None):
    """For each proper kept subset, max over retained predicate suppression."""
    k = len(dc.predicates)
    full = (1 << k) - 1
    best = 1.0
    completed = 0
    reported = 0
    for kept in range(1, full):
        if kept & (kept - 1) == 0:
            candidate = cs_terms[kept.bit_length() - 1]
        else:
            candidate = 0.0
            for i in range(k):
                bit = 1 << i
                if not kept & bit:
                    continue
                full_context = full ^ bit
                reduced_context = kept ^ bit
                term = posterior_nested(
                    int(supports[full_context]), int(supports[reduced_context]),
                    int(supports[full]), int(supports[kept]), args,
                    None, cache)
                candidate = max(candidate, term)
                if candidate >= best:
                    break
        best = min(best, candidate)
        completed += 1
        if progress is not None and completed - reported >= 64:
            progress.advance(completed - reported)
            reported = completed
        if best == 0.0:
            break
    if progress is not None and completed > reported:
        progress.advance(completed - reported)
    return best


def weighted_geometric(values, weights):
    if any(not math.isfinite(float(x)) or float(x) < 0 for x in values):
        return float("nan")
    if any(v == 0 and w > 0 for v, w in zip(values, weights)):
        return 0.0
    return float(math.exp(sum(w * math.log(v) for v, w in zip(values, weights)
                              if w > 0) / sum(weights)))


def weighted_arithmetic(values, weights):
    """Normalize by weight sum."""
    return float(sum(v * w for v, w in zip(values, weights)) / sum(weights))



def batch_candidates(pending, start, args, cache):
    """Greedy bounded, overlap-preferring batch; skip DCs covered by a parent.

    Supersets are first, so their histogram can be projected into later subsets.
    The overlap preference maximizes reuse of pairwise predicate mask arrays.
    """
    selected = [pending[start]]
    keys_in_batch = set(selected[0][0])
    existing = {selected[0][0]}
    lookahead = pending[start + 1:start + 1 + max(32, args.batch_size * 6)]
    while len(selected) < args.batch_size:
        choices = []
        for item in lookahead:
            key = item[0]
            if (key in existing or
                    any(is_submultiset(key, parent[0]) for parent in selected) or
                    cache.has_histogram_cover(key)):
                continue
            unique_additions = len(set(key) - keys_in_batch)
            overlap = len(set(key) & keys_in_batch)
            # Bound pair-block mask cache to approx 64 MiB PER worker.
            # Every predicate's mask is one byte per pair cell.
            mask_budget = max(1, (64 * 1024 * 1024) // max(1, args._effective_pair_cells))
            if len(keys_in_batch) + unique_additions > mask_budget:
                continue
            choices.append((-overlap, unique_additions, -len(key), key, item))
        if not choices:
            break
        choice = min(choices)[-1]
        selected.append(choice)
        existing.add(choice[0])
        keys_in_batch.update(choice[0])
        lookahead.remove(choice)
    return selected


# Public combined score fields deliberately describe both the aggregation and inputs.
GEO3 = "combined_geometric_pc_sr_confidence"
PRIMARY_SCORE = "combined_score"
Q4_WEIGHTS = (0.3, 0.3, 0.3, 0.1)
MEAN3 = "combined_arithmetic_pc_sr_confidence"
MEAN4 = "combined_arithmetic_pc_sr_confidence_succinctness"


def score_primary(dc, evaluator, args, cache, histogram=None,
                  precomputed_basic=None, precomputed_supports=None,
                  cache_status="computed", label=None):
    """Compute the posterior measures on a canonical DC.

    Q4 is calculated on each original DC after restoring its identity, since
    canonical operand reversal can change the distinct operator count.
    """
    started = time.perf_counter()
    label = label or "DC #{}".format(dc.id)
    if args.verbose >= 3:
        LOG.debug("%s START | %s", label, dc.original)
    k = len(dc.predicates)
    key = tuple(predicate_key(p) for p in dc.predicates)
    if precomputed_basic is not None:
        total, joint, marginals, rests = precomputed_basic
    else:
        if histogram is None:
            histogram = evaluator.histogram(
                dc, args.progress_seconds if args.verbose >= 3 else None,
                label + " tuple-pair scan")
        total, joint, marginals, rests = basic_from_histogram(histogram, k)

    t_cs = time.perf_counter()
    cs, cs_terms = score_cs(total, joint, marginals, rests, args, dc, cache)
    cs_seconds = time.perf_counter() - t_cs
    t_confidence = time.perf_counter()
    confidence = score_confidence(joint, rests, args, dc, cache)
    confidence_seconds = time.perf_counter() - t_confidence
    pc_seconds = 0.0
    sr_seconds = 0.0
    cache.remember_basic(key, joint, marginals, rests)

    # Positive thresholds intentionally approximate PC/SR; default 0 is exact.
    shortcut = cs == 0.0 or cs < args.suppression_threshold
    if shortcut:
        pc = sr = cs
    else:
        supports = precomputed_supports
        if supports is None:
            if histogram is None:
                histogram = evaluator.histogram(
                    dc, args.progress_seconds if args.verbose >= 3 else None,
                    label + " tuple-pair scan")
            supports = subset_supports(histogram, k)
        if int(supports[0]) != total or int(supports[-1]) != joint:
            raise AssertionError("Histogram/zeta support totals disagree")
        cache.remember_all_supports(key, supports)
        pc_progress = (ProgressReporter(label + " PC partitions", (1 << (k - 1)) - 1,
                                        args.progress_seconds) if args.verbose >= 3 else None)
        t_pc = time.perf_counter()
        pc = score_pc(supports, total, args, dc, cs_terms, cache, pc_progress)
        pc_seconds = time.perf_counter() - t_pc
        sr_progress = (ProgressReporter(label + " SR subsets", (1 << k) - 2,
                                        args.progress_seconds) if args.verbose >= 3 else None)
        t_sr = time.perf_counter()
        sr = score_sr(supports, args, dc, cs_terms, cache, sr_progress)
        sr_seconds = time.perf_counter() - t_sr
        if pc > cs + 1e-12 or sr > cs + 1e-12:
            raise AssertionError("The CS upper bound is violated")

    return {
        "source_dc_id": dc.id, "source_line": dc.line,
        "constraint": dc.original, "predicate_count": k,
        "suppression": cs, "partition_coupling": pc, "subset_reduction": sr,
        "confidence": confidence,
        "pc_sr_status": "suppression_shortcut" if shortcut else "computed",
        "cache_status": cache_status, "violation_pairs": joint,
        "total_ordered_pairs": total,
        "runtime_pair_count_seconds": 0.0,
        "runtime_cs_seconds": cs_seconds,
        "runtime_pc_seconds": pc_seconds,
        "runtime_sr_seconds": sr_seconds,
        "runtime_confidence_seconds": confidence_seconds,
        "runtime_dc_seconds": time.perf_counter() - started,
        "dc_runtime_first_combined_seconds": time.perf_counter() - started,
    }


def rank_phase_one(dcs, evaluator, args, cache):
    """Compute Q4 for one file; reuse posterior measures for canonical duplicates."""
    unique = {}
    originals = {}
    for dc in dcs:
        if len(dc.predicates) < 2:
            continue
        key, normalized = canonical_dc(dc)
        if key in unique:
            # Treat the file as a multiset for reporting, but score only once.
            # Each occurrence receives its own original source ID below.
            continue
        predicate_keys = [predicate_key(p) for p in normalized.predicates]
        if len(set(predicate_keys)) != len(predicate_keys):
            raise ValueError("DC #{} repeats a predicate; remove duplicates "
                             "before ranking.".format(dc.id))
        unique[key] = normalized
        originals[key] = dc

    ordered = sorted(unique.items(), key=lambda item: (-len(item[0]), item[0]))
    scored = {}
    total = len(ordered)
    labels = {key: "[DC {}/{}] #{}".format(i, total, originals[key].id)
              for i, (key, _) in enumerate(ordered, 1)}
    LOG.info("Ranking one DC file: %d multi-predicate DCs, %d single-predicate DCs",
             total, sum(len(dc.predicates) == 1 for dc in dcs))
    position = 0
    milestones = max(1, total // 10)
    last_logged = 0

    def record_success(key, row):
        nonlocal last_logged
        scored[key] = row
        if args.verbose >= 2:
            source = {
                "computed": "FRESH scan", "histogram_projection": "CACHE histogram projection",
                "support_reuse": "CACHE supports", "support_shortcut": "CACHE CS shortcut",
            }.get(row["cache_status"], row["cache_status"])
            LOG.debug("%s DONE | %-26s | CS=%.5f PC=%.5f SR=%.5f "
                      "Conf=%.5f | %.2fs",
                      labels[key], source, row["suppression"],
                      row["partition_coupling"], row["subset_reduction"],
                      row["confidence"],
                      row["dc_runtime_first_combined_seconds"])
        if len(scored) == total or len(scored) - last_logged >= milestones:
            last_logged = len(scored)
            LOG.info("Posterior-measure phase %d/%d DCs (%.0f%%), fresh=%d, projected=%d, "
                     "posterior hits=%d", len(scored), total, 100.0 * len(scored) / max(1, total),
                     cache.stats["fresh_histograms"], cache.stats["histogram_projections"],
                     cache.stats["posterior_hits"])

    while position < total:
        key, dc = ordered[position]
        if key in scored:
            position += 1
            continue
        label = labels[key]
        try:
            basic = cache.cached_basic(key)
            if basic is not None:
                cs, _ = score_cs(*basic, args, dc, cache)
                if cs == 0.0 or cs < args.suppression_threshold:
                    record_success(key, score_primary(
                        dc, evaluator, args, cache, precomputed_basic=basic,
                        cache_status="support_shortcut", label=label))
                    cache.stats["support_shortcuts"] += 1
                    position += 1
                    continue
                full_supports = cache.cached_full_supports(key)
                if full_supports is not None:
                    record_success(key, score_primary(
                        dc, evaluator, args, cache, precomputed_basic=basic,
                        precomputed_supports=full_supports,
                        cache_status="support_reuse", label=label))
                    position += 1
                    continue
            projected = cache.projected_histogram(key)
            if projected is not None:
                record_success(key, score_primary(dc, evaluator, args, cache,
                                                  histogram=projected,
                                                  cache_status="histogram_projection", label=label))
                cache.put_histogram(key, projected)
                position += 1
                continue

            batch = batch_candidates(ordered, position, args, cache)
            batch = [(k, d) for k, d in batch if k not in scored]
            evidence_backend = hasattr(evaluator, "source")
            LOG.debug("%s %s batch | %d DCs, %d distinct predicates, workers=%d",
                      label, "EVIDENCE" if evidence_backend else "FRESH", len(batch),
                      len(set(p for k, _ in batch for p in k)), args.workers)
            histogram_started = time.perf_counter()
            try:
                histograms = evaluator.histograms_batch(
                    [d for _, d in batch], args.workers,
                    args.progress_seconds if args.verbose >= 3 else None)
            except Exception as exc:
                if evidence_backend:
                    raise  # Never silently change an evidence backend after a failure.
                LOG.warning("Batch failed, retrying individually: %s", exc)
                histograms = [evaluator.histogram(
                    d, args.progress_seconds if args.verbose >= 3 else None,
                    labels[k] + " tuple-pair scan") for k, d in batch]
            hist_compute_seconds = time.perf_counter() - histogram_started
            with cache.lock:
                timing_key = ("evidence_histogram_batch_seconds" if evidence_backend
                              else "fresh_histogram_batch_compute_seconds")
                cache.stats[timing_key] += hist_compute_seconds
            hist_seconds_each = hist_compute_seconds / len(batch)
            if evidence_backend:
                cache.stats["evidence_histogram_batches"] += 1
            else:
                cache.stats["pairwise_batches"] += 1
                cache.stats["fresh_histograms"] += len(batch)
            for (k, d), histogram in zip(batch, histograms):
                cache.put_histogram(k, histogram)
                row = score_primary(d, evaluator, args, cache, histogram=histogram,
                                    cache_status=evaluator.source(d) if evidence_backend else "computed", label=labels[k])
                row["runtime_pair_count_seconds"] = hist_seconds_each
                row["dc_runtime_first_combined_seconds"] += hist_seconds_each
                row["runtime_dc_seconds"] += hist_seconds_each
                record_success(k, row)
        except Exception as exc:
            raise RuntimeError("Scoring failed for {} (source line {}): {}: {}".format(
                label, originals[key].line, type(exc).__name__, exc)) from exc
        position += 1

    # Restore ORIGINAL DC identity and input order before subsequent stages.
    result = []
    for original in dcs:
        if len(original.predicates) < 2:
            continue
        key, _ = canonical_dc(original)
        row = dict(scored[key])
        row.update(source_dc_id=original.id, source_line=original.line,
                   constraint=original.original)
        # Count syntactic symbols on the original, noncanonical DC.
        combined_started = time.perf_counter()
        succinctness = symbol_succinctness(original)
        score = weighted_geometric(
            (row["partition_coupling"], row["subset_reduction"],
             row["confidence"], succinctness), Q4_WEIGHTS)
        row.update(succinctness=succinctness, combined_score=score)
        combined_elapsed = time.perf_counter() - combined_started
        row["runtime_q4_aggregation_seconds"] = combined_elapsed
        row["runtime_dc_seconds"] += combined_elapsed
        row["dc_runtime_first_combined_seconds"] += combined_elapsed
        LOG.debug("DC #%d Q4=%.6g S=%.6g", original.id, score, succinctness)
        result.append(row)
    return result

