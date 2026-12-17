#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Score thresholding and bounded SMT implication for ranked DCs."""
from __future__ import print_function

import argparse
import ast
import csv
import itertools
import json
import logging
import math
import multiprocessing
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .comparison import ORDER_OPS

LOGGER = logging.getLogger("dc-filter")

GEO3 = "combined_geometric_pc_sr_confidence"
GEO4 = "combined_geometric_pc_sr_confidence_succinctness"
MEAN3 = "combined_arithmetic_pc_sr_confidence"
MEAN4 = "combined_arithmetic_pc_sr_confidence_succinctness"
SCORE_ALIASES = {
    "combined_score": "combined_score", "combined_score_2": GEO4,
    "combined_score_3": MEAN3, "combined_score_4": MEAN4,
    "geo3": GEO3, "geo4": GEO4, "dcsieve": GEO4, "q4": GEO4, "mean3": MEAN3, "mean4": MEAN4,
    "pc": "PC", "sr": "SR",
    "conf": "confidence", "cs": "suppression",
}
MEASURE_ALIASES = {
    "pc": "PC", "partition_coupling": "PC",
    "partition-coupling": "PC",
    "sr": "SR", "subset_reduction": "SR",
    "subset-reduction": "SR",
    "confidence": "confidence", "conf": "confidence",
    "succinctness": "succinctness", "succ": "succinctness",
    "cs": "suppression", "suppression": "suppression",
    "conditional_suppression": "suppression",
}
OPS = {
    "EQ": "==", "EQUAL": "==", "=": "==", "==": "==",
    "IQ": "!=", "NE": "!=", "NEQ": "!=", "UNEQ": "!=",
    "UNEQUAL": "!=", "NOTEQ": "!=", "!=": "!=", "<>": "!=",
    "LT": "<", "LESS": "<", "<": "<",
    "LTE": "<=", "LE": "<=", "LEQ": "<=", "LESS_EQUAL": "<=", "<=": "<=",
    "GT": ">", "GREATER": ">", ">": ">",
    "GTE": ">=", "GE": ">=", "GEQ": ">=", "GREATER_EQUAL": ">=", ">=": ">=",
}


def configure_logging(verbosity):
    LOGGER.handlers[:] = []
    level = logging.DEBUG if verbosity >= 2 else logging.INFO if verbosity else logging.WARNING
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    LOGGER.setLevel(level)
    handler.setLevel(level)
    LOGGER.addHandler(handler)
    LOGGER.propagate = False
    LOGGER.debug("DEBUG enabled (-v count: %d)", verbosity)


def split_top(text, separator):
    parts, last, depth, quote, escaped = [], 0, 0, None, False
    for idx, ch in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == separator and depth == 0:
            parts.append(text[last:idx].strip())
            last = idx + 1
    parts.append(text[last:].strip())
    return [p for p in parts if p]


@dataclass(frozen=True)
class Operand:
    kind: str
    column: str = None
    value: object = None
    alias: str = None


@dataclass(frozen=True)
class Predicate:
    op: str
    left: Operand
    right: Operand


@dataclass(frozen=True)
class DC:
    predicates: tuple
    aliases: tuple
    text: str


def parse_operand(text):
    token = text.strip()
    match = re.fullmatch(r"([A-Za-z_]\w*)\.(.+)", token)
    if match:
        col = match.group(2).strip().strip("`")
        if len(col) >= 2 and col[0] == col[-1] and col[0] in ("'", '"'):
            col = col[1:-1]
        return Operand("column", column=col, alias=match.group(1))
    if token.casefold() in ("null", "none", "nan"):
        raise ValueError("NULL operands require explicit domain/missing-value semantics; cannot safely infer: " + token)
    if token.casefold() in ("true", "false"):
        return Operand("constant", value=(token.casefold() == "true"))
    try:
        value = ast.literal_eval(token)
    except (SyntaxError, ValueError, TypeError):
        raise ValueError("Cannot parse DC operand: {!r}".format(token))
    if not isinstance(value, (str, int, float, bool)):
        raise ValueError("Unsupported DC constant: {!r}".format(value))
    return Operand("constant", value=value)


def parse_predicate(text):
    m = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*\((.*)\)\s*", text)
    if m and m.group(1).upper() in OPS:
        operands = split_top(m.group(2), ",")
        if len(operands) != 2:
            raise ValueError("Expected two operands in {!r}".format(text))
        op = OPS[m.group(1).upper()]
        left, right = [parse_operand(x) for x in operands]
    else:
        m = re.fullmatch(r"\s*(.+?)\s*(<=|>=|!=|<>|==|=|<|>)\s*(.+?)\s*", text)
        if m is None:
            raise ValueError("Cannot parse predicate: {!r}".format(text))
        op = OPS[m.group(2)]
        left, right = parse_operand(m.group(1)), parse_operand(m.group(3))
    return Predicate(op, left, right)


def parse_dc(text):
    value = text.strip().rstrip(";")
    if (value.startswith("!(") or value.startswith("¬(")) and value.endswith(")"):
        value = value[2:-1]
    elif re.match(r"^NOT\s*\(", value, re.I) and value.endswith(")"):
        value = value[value.index("(") + 1:-1]
    parts = split_top(value, "&")
    if len(parts) == 1:
        parts = split_top(value, "^")
    preds, declared = [], []
    for part in parts:
        if re.fullmatch(r"[A-Za-z_]\w*", part):
            if part not in declared:
                declared.append(part)
        else:
            preds.append(parse_predicate(part))
    if not preds:
        raise ValueError("DC has no predicates")
    used = {op.alias for p in preds for op in (p.left, p.right) if op.kind == "column"}
    aliases = sorted(used, key=lambda x: (re.sub(r"\d+$", "", x), int(re.search(r"\d+$", x).group(0)) if re.search(r"\d+$", x) else -1, x))
    if len(aliases) == 1 and len(declared) == 2:
        aliases = [x for x in declared if x in used] + [x for x in declared if x not in used]
    elif not aliases and len(declared) == 2:
        aliases = declared
    if len(aliases) != 2 or set(declared) - set(aliases):
        raise ValueError("Expected exactly two tuple aliases, got {}".format(aliases))
    return DC(tuple(preds), tuple(aliases), text.strip())


def parse_list(values):
    return [piece.strip() for item in (values or []) for piece in item.split(",") if piece.strip()]


def resolve_score_columns(tokens, headings):
    requested = parse_list(tokens)
    if not requested:
        raise ValueError("At least one --score-column must be supplied")
    resolved = []
    for raw in requested:
        col = raw if raw in headings else SCORE_ALIASES.get(raw.casefold(), raw)
        # Backward compatibility with older ranker columns.
        if col not in headings and raw.casefold() == "combined_score" and "combined_score" in headings:
            col = "combined_score"
        if col not in headings:
            raise ValueError("Score column {!r} (resolved to {!r}) is absent. Available: {}".format(
                raw, col, ", ".join(headings)))
        if col not in resolved:
            resolved.append(col)
    return resolved


def parse_thresholds(values):
    output = {}
    for pair in parse_list(values):
        if ":" not in pair:
            raise ValueError("Individual thresholds must use NAME:VALUE, e.g. PC:0.2")
        name, amount = pair.rsplit(":", 1)
        col = MEASURE_ALIASES.get(name.strip().casefold())
        if col is None:
            raise ValueError("Unknown individual measure {!r}".format(name))
        try:
            threshold = float(amount)
        except ValueError:
            raise ValueError("Invalid threshold: {!r}".format(pair))
        if not math.isfinite(threshold) or not 0 <= threshold <= 1:
            raise ValueError("Threshold must lie in [0,1]: {!r}".format(pair))
        if col in output:
            raise ValueError("Duplicate individual threshold for {}".format(col))
        output[col] = threshold
    return output


def read_rankings(path):
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        headings = reader.fieldnames
        if not headings:
            raise ValueError("Ranking file has no CSV header")
        if "constraint" not in headings:
            raise ValueError("Ranking CSV must have a 'constraint' column")
        rows = list(reader)
    if not rows:
        LOGGER.warning("Ranking file has no DC rows")
    return headings, rows


def require_float(row, name, index):
    raw = row.get(name, "")
    try:
        result = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Row {}: missing or invalid {!r}: {!r}".format(index, name, raw))
    if not math.isfinite(result):
        raise ValueError("Row {}: non-finite {!r}: {!r}".format(index, name, raw))
    return result


def calculate_gap(rows, column):
    positives = sorted((row["_scores"][column] for row in rows
                        if row["_scores"][column] > 0), reverse=True)
    if not positives:
        return None, None, 0.0
    # Include the drop to zero; choose the last maximizing index.
    gaps = [positives[i] - (positives[i + 1] if i + 1 < len(positives) else 0.0)
            for i in range(len(positives))]
    largest = max(gaps)
    idx = max(i for i, gap in enumerate(gaps) if gap >= largest - 1e-14)
    return positives[idx], idx + 1, largest


class ColumnTypes:
    """Infer Z3 cell sorts consistently across compared attributes.

    Equality-only columns default to String, ordering to Real or String.
    Constants and explicit types can refine the sort. Equality in SMT is equality
    in that sort, unlike raw CSV text equality during scoring. No missing-value
    or finite-domain assumptions are encoded.
    """
    def __init__(self, dcs, user_types, order_mode):
        parent = {}

        def root(col):
            parent.setdefault(col, col)
            if parent[col] != col:
                parent[col] = root(parent[col])
            return parent[col]

        def union(left, right):
            l, r = root(left), root(right)
            if l != r:
                parent[r] = l

        for dc in dcs:
            for pred in dc.predicates:
                cols = [o.column for o in (pred.left, pred.right) if o.kind == "column"]
                for col in cols:
                    root(col)
                if len(cols) == 2:
                    union(cols[0], cols[1])
        # A caller can supply inferred string sorts (e.g. from a full-pipeline
        # dataset scan). Constants in those components must be treated
        # as their textual representations to match ranking's string fallback.
        forced_string_roots = {root(col) for col, typ in user_types.items()
                               if typ == "string" and col in parent}
        if order_mode == "string":
            typed_roots = {root(col) for col, typ in user_types.items()
                           if typ != "string" and col in parent}
            forced_string_roots.update(
                root(o.column) for dc in dcs for pred in dc.predicates
                if pred.op in ORDER_OPS for o in (pred.left, pred.right)
                if o.kind == "column" and root(o.column) not in typed_roots)
        needs = {component: {"string"} for component in forced_string_roots}
        for dc in dcs:
            for pred in dc.predicates:
                cols = [o.column for o in (pred.left, pred.right) if o.kind == "column"]
                if pred.op in ORDER_OPS:
                    for col in cols:
                        # Ordering defaults, overridable per connected component.
                        needs.setdefault(root(col), set()).add("ordered:" + order_mode)
                for op in (pred.left, pred.right):
                    if op.kind == "constant":
                        explicit = ("bool" if isinstance(op.value, bool) else
                                    "real" if isinstance(op.value, (int, float)) else "string")
                        for col in cols:
                            if root(col) in forced_string_roots and explicit in ("real", "int", "bool"):
                                continue  # Compare the textual form of the literal.
                            needs.setdefault(root(col), set()).add(explicit)
        for col, typ in user_types.items():
            if col not in parent:
                raise ValueError("--column-types references unknown column {!r}".format(col))
            needs.setdefault(root(col), set()).add(typ)
        self.kinds = {}
        for col in parent:
            demands = needs.get(root(col), set())
            specified = demands & {"string", "real", "int", "bool"}
            if "string" in specified and ("real" in specified or "int" in specified or "bool" in specified):
                raise ValueError("Conflicting string and non-string requirements for column {!r}".format(col))
            if "bool" in specified and ("real" in specified or "int" in specified):
                raise ValueError("Conflicting Boolean and numeric requirements for column {!r}".format(col))
            if "real" in specified and "int" in specified:
                # Keep Real unless every explicit annotation in the component is Int.
                annotations = {typ for colname, typ in user_types.items() if root(colname) == root(col)}
                actual = "int" if annotations == {"int"} else "real"
            elif specified:
                actual = "real" if "real" in specified else next(iter(specified))
            elif "ordered:string" in demands:
                actual = "string"
            elif "ordered:numeric" in demands:
                actual = "real"
            else:
                actual = "string"
            if ("ordered:numeric" in demands or "ordered:string" in demands) and actual == "bool":
                raise ValueError("Ordering is unsupported for Boolean column {!r}".format(col))
            self.kinds[col] = actual


def parse_column_types(tokens):
    result = {}
    for pair in parse_list(tokens):
        if ":" not in pair:
            raise ValueError("--column-types requires Column:type[,Column:type], type=string|real|int|bool")
        col, kind = [x.strip() for x in pair.rsplit(":", 1)]
        if not col or kind.casefold() not in ("string", "real", "int", "bool"):
            raise ValueError("Invalid --column-types entry: {}".format(pair))
        if col in result and result[col] != kind.casefold():
            raise ValueError("Conflicting column type for {!r}".format(col))
        result[col] = kind.casefold()
    return result


class SMTWorker:
    """One Z3 context per thread. Never share Z3 ASTs across worker threads."""
    def __init__(self, dcs, kinds, timeout_ms):
        import z3
        self.z3 = z3
        self.ctx = z3.Context()
        self.dcs = dcs
        self.kinds = kinds
        self.timeout_ms = timeout_ms
        self.vars = {}
        self.bodies = {}
        self.source_clauses = {}
        self.solver = z3.Solver(ctx=self.ctx)
        if timeout_ms:
            self.solver.set("timeout", timeout_ms)
        self.current_target = None

    def variable(self, alias_slot, name):
        key = (alias_slot, name)
        if key not in self.vars:
            kind = self.kinds[name]
            label = "row{}__{}".format(alias_slot, name.encode("utf-8").hex())
            if kind == "string":
                result = self.z3.String(label, ctx=self.ctx)
            elif kind == "int":
                result = self.z3.Int(label, ctx=self.ctx)
            elif kind == "bool":
                result = self.z3.Bool(label, ctx=self.ctx)
            else:
                result = self.z3.Real(label, ctx=self.ctx)
            self.vars[key] = result
        return self.vars[key]

    def term(self, operand, dc, swapped, expected_kind):
        z3 = self.z3
        if operand.kind == "column":
            slot = dc.aliases.index(operand.alias) ^ int(swapped)
            return self.variable(slot, operand.column)
        value = operand.value
        if expected_kind == "bool":
            if not isinstance(value, bool):
                raise ValueError("Non-boolean constant {!r} in Boolean comparison".format(value))
            return z3.BoolVal(value, ctx=self.ctx)
        if expected_kind == "string":
            # The ranker represents column values as CSV strings. When an
            # ordered column falls back to lexicographic comparison, match its
            # textual representation for numeric literals too.
            return z3.StringVal(str(value), ctx=self.ctx)
        if isinstance(value, str):
            raise ValueError("String constant {!r} in numeric comparison".format(value))
        if isinstance(value, bool):
            value = int(value)
        if expected_kind == "int":
            if not isinstance(value, int):
                raise ValueError("Non-integer constant {!r} for Int sort".format(value))
            return z3.IntVal(value, ctx=self.ctx)
        return z3.RealVal(str(value), ctx=self.ctx)

    def predicate(self, p, dc, swapped):
        z3 = self.z3
        cols = [x.column for x in (p.left, p.right) if x.kind == "column"]
        if cols:
            kind = self.kinds[cols[0]]
        else:
            val = p.left.value
            kind = "string" if isinstance(val, str) else "real"
        a = self.term(p.left, dc, swapped, kind)
        b = self.term(p.right, dc, swapped, kind)
        # Compare values in the chosen logical sort (not CSV spellings).
        if p.op == "==":
            return a == b
        if p.op == "!=":
            return a != b
        # Z3Py SeqRef overloads <, <=, > and >= for lexicographic ordering.
        # No top-level z3.StrLT / z3.StrLE functions are needed.
        # The same operators work for numeric Z3 expressions (ArithRef).
        return {"<": lambda: a < b, "<=": lambda: a <= b,
                ">": lambda: a > b, ">=": lambda: a >= b}[p.op]()

    def body(self, index, swapped):
        key = index, bool(swapped)
        if key not in self.bodies:
            dc = self.dcs[index]
            self.bodies[key] = self.z3.And(*[self.predicate(p, dc, swapped)
                                              for p in dc.predicates])
        return self.bodies[key]

    def source_clause(self, index):
        if index not in self.source_clauses:
            # Both assignments of a binary DC's two distinct tuple variables.
            self.source_clauses[index] = self.z3.And(
                self.z3.Not(self.body(index, False)),
                self.z3.Not(self.body(index, True)))
        return self.source_clauses[index]

    def check(self, target, group):
        """Return decision, explanation, and measured worker durations.

        Only runtime_smt_solver_check_cumulative_seconds times solver.check(),
        excluding Z3 expression construction, solver.push/add/pop, and scheduling.
        """
        started = time.perf_counter()
        z3 = self.z3
        if target != self.current_target:
            self.solver.reset()
            if self.timeout_ms:
                self.solver.set("timeout", self.timeout_ms)
            self.solver.add(self.body(target, False))
            self.current_target = target
        self.solver.push()
        cleanup_seconds = 0.0
        try:
            for idx in group:
                self.solver.add(self.source_clause(idx))
            before_check = time.perf_counter()
            result = self.solver.check()
            solver_seconds = time.perf_counter() - before_check
            if result == z3.unsat:
                decision, reason = "implied", ""
            elif result == z3.sat:
                decision, reason = "not_implied", ""
            else:
                decision, reason = "unknown", self.solver.reason_unknown()
        finally:
            cleanup_start = time.perf_counter()
            self.solver.pop()
            cleanup_seconds = time.perf_counter() - cleanup_start
        return decision, reason, {
            "runtime_smt_worker_prepare_cumulative_seconds": before_check - started,
            "runtime_smt_solver_check_cumulative_seconds": solver_seconds,
            "runtime_smt_worker_cleanup_cumulative_seconds": cleanup_seconds,
        }


_PROCESS_SMT_WORKER = None


def _process_smt_init(dcs, kinds, timeout_ms):
    global _PROCESS_SMT_WORKER
    _PROCESS_SMT_WORKER = SMTWorker(dcs, kinds, timeout_ms)


def _process_smt_check(item):
    target, group = item
    return _PROCESS_SMT_WORKER.check(target, group)


class ImplicationEngine:
    def __init__(self, dcs, kinds, workers, timeout_ms, workers_type="threading"):
        try:
            import z3  # noqa: F401
        except ImportError:
            raise ValueError("SMT implication requires z3-solver. Install with: "
                             "python -m pip install -r requirements.txt")
        self.dcs = dcs
        self.kinds = kinds
        self.workers = workers
        self.timeout_ms = timeout_ms
        self.local = threading.local()
        self.workers_type = workers_type
        if workers <= 1:
            self.executor = None
        elif workers_type == "multiprocessing":
            self.executor = ProcessPoolExecutor(
                max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                initializer=_process_smt_init,
                initargs=(dcs, kinds, timeout_ms))
        else:
            self.executor = ThreadPoolExecutor(max_workers=workers)

    def close(self):
        if self.executor is not None:
            self.executor.shutdown(wait=True)

    def check_one(self, target, group):
        worker = getattr(self.local, "worker", None)
        if worker is None:
            worker = SMTWorker(self.dcs, self.kinds, self.timeout_ms)
            self.local.worker = worker
        return worker.check(target, group)

    def find_witness(self, target, accepted, h, strategy):
        """Return implication witness, checks actually executed, unknowns, metrics.

        An already submitted parallel batch is fully consumed even if one future
        implies the target. This avoids silently omitting completed Z3 calls from
        runtime accounting, and preserves the earliest witness in combination order.
        """
        started = time.perf_counter()
        metrics = Counter()
        if not accepted or h <= 0:
            return None, 0, 0, dict(metrics)
        sizes = ([min(h, len(accepted))] if strategy == "maximal" else
                 list(range(1, min(h, len(accepted)) + 1)))
        witness = None
        for size in sizes:
            generated = time.perf_counter()
            combinations = itertools.combinations(accepted, size)
            metrics["runtime_smt_group_generation_seconds"] += time.perf_counter() - generated
            while True:
                generated = time.perf_counter()
                batch = list(itertools.islice(combinations, self.workers if self.executor else 1))
                metrics["runtime_smt_group_generation_seconds"] += time.perf_counter() - generated
                if not batch:
                    break
                if self.executor is None:
                    # Single-worker call occurs directly; no future/scheduling time.
                    results = [self.check_one(target, batch[0])]
                else:
                    dispatched = time.perf_counter()
                    if self.workers_type == "multiprocessing":
                        futures = [self.executor.submit(_process_smt_check, (target, group))
                                   for group in batch]
                    else:
                        futures = [self.executor.submit(self.check_one, target, group)
                                   for group in batch]
                    metrics["runtime_smt_dispatch_seconds"] += time.perf_counter() - dispatched
                    results = []
                    for future in futures:
                        waited = time.perf_counter()
                        results.append(future.result())
                        metrics["runtime_smt_future_wait_seconds"] += time.perf_counter() - waited
                for group, (verdict, detail, durations) in zip(batch, results):
                    handled = time.perf_counter()
                    metrics["smt_checks_executed"] += 1
                    metrics.update(durations)
                    if verdict == "unknown":
                        metrics["smt_unknown_executed"] += 1
                        LOGGER.debug("SMT unknown: target %d, group %s (%s)", target + 1, group, detail)
                    elif verdict == "implied" and witness is None:
                        witness = group
                    metrics["runtime_smt_result_processing_seconds"] += time.perf_counter() - handled
                if witness is not None:
                    break
            if witness is not None:
                break
        metrics["runtime_smt_engine_wall_seconds"] += time.perf_counter() - started
        metrics["runtime_smt_scheduling_measured_seconds"] = sum(metrics[key] for key in (
            "runtime_smt_dispatch_seconds", "runtime_smt_group_generation_seconds",
            "runtime_smt_result_processing_seconds"))
        return witness, int(metrics["smt_checks_executed"]), int(metrics["smt_unknown_executed"]), dict(metrics)


def slug(text):
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")
    return safe[:140] or "score"


def write_csv(path, headers, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_dc_txt(path, rows):
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(row["constraint"].strip() + "\n")


def run_filter(rows, score, opts, thresholds, engine):
    started = time.perf_counter()
    if opts.filtering_type == "gap":
        threshold, cut_index, gap = calculate_gap(rows, score)
        LOGGER.info("Gap for %s: tau=%s (cut after positive position %s; drop %.6g)",
                    score, threshold, cut_index, gap)
    else:
        threshold, cut_index, gap = (opts.threshold, None, None) if opts.filtering_type == "combined" else (None, None, None)
    ordered = sorted(rows, key=lambda x: (-x["_scores"][score], x["_source_pos"]))
    audit, eligible = [], []
    for record in ordered:
        value = record["_scores"][score]
        failures = []
        if opts.filtering_type != "none" and value <= 0:
            failures.append("non_positive_score")
        if opts.filtering_type in ("combined", "gap"):
            if threshold is None or value < threshold:
                failures.append("score_below_threshold")
        if opts.filtering_type == "individual":
            for name, limit in thresholds.items():
                if record["_scores"][name] < limit:
                    failures.append("{}<{:.12g}".format(name, limit))
        out_row = dict(record["_raw"])
        out_row.update(filter_score_column=score, filter_score_value=value,
                       threshold_used="" if threshold is None else threshold,
                       filter_status="threshold_removed" if failures else "eligible",
                       filter_reason="; ".join(failures), filter_rank="",
                       implied_by_source_dc_ids="", implied_by_constraints="",
                       implication_group_size="", implication_tests=0,
                       implication_unknown=0, smt_solver_seconds=0.0,
                       smt_worker_prepare_seconds=0.0, smt_worker_cleanup_seconds=0.0,
                       smt_dispatch_seconds=0.0, smt_future_wait_seconds=0.0,
                       smt_scheduling_measured_seconds=0.0, smt_checks_executed=0)
        audit.append(out_row)
        if not failures:
            eligible.append((record, out_row))
    threshold_sec = time.perf_counter() - started
    LOGGER.info("Threshold [%s]: %d/%d eligible (%.3fs)", score,
                len(eligible), len(rows), threshold_sec)

    logic_start = time.perf_counter()
    accepted = []  # Store source indexes: these are also SMT DC indexes.
    checks_total, unknown_total, removed_by_implication = 0, 0, 0
    smt_timings = Counter()
    for pos, (record, out_row) in enumerate(eligible, 1):
        idx = record["_source_pos"]
        LOGGER.debug("[%s][DC %d/%d] id=%s score=%.6g START", score, pos,
                     len(eligible), record["_raw"].get("dc_id", record["_raw"].get("source_dc_id", idx + 1)), record["_scores"][score])
        if opts.verbose >= 3:
            LOGGER.debug("    %s", record["_raw"]["constraint"])
        witness, checked, unknown, measured = (engine.find_witness(idx, accepted, opts.h, opts.group_strategy)
                                     if engine is not None and opts.h > 0 and accepted else (None, 0, 0, {}))
        smt_timings.update(measured)
        out_row["smt_solver_seconds"] = measured.get("runtime_smt_solver_check_cumulative_seconds", 0.0)
        out_row["smt_worker_prepare_seconds"] = measured.get("runtime_smt_worker_prepare_cumulative_seconds", 0.0)
        out_row["smt_worker_cleanup_seconds"] = measured.get("runtime_smt_worker_cleanup_cumulative_seconds", 0.0)
        out_row["smt_dispatch_seconds"] = measured.get("runtime_smt_dispatch_seconds", 0.0)
        out_row["smt_future_wait_seconds"] = measured.get("runtime_smt_future_wait_seconds", 0.0)
        out_row["smt_scheduling_measured_seconds"] = measured.get("runtime_smt_scheduling_measured_seconds", 0.0)
        out_row["smt_checks_executed"] = checked
        checks_total += checked
        unknown_total += unknown
        out_row["implication_tests"] = checked
        out_row["implication_unknown"] = unknown
        if witness is not None:
            out_row["filter_status"] = "implication_removed"
            out_row["filter_reason"] = "implied_by_accepted_subset"
            out_row["implication_group_size"] = len(witness)
            out_row["implied_by_source_dc_ids"] = ",".join(
                str(rows[i]["_raw"].get("dc_id", rows[i]["_raw"].get("source_dc_id", i + 1))) for i in witness)
            out_row["implied_by_constraints"] = json.dumps(
                [rows[i]["_raw"]["constraint"] for i in witness], ensure_ascii=False)
            removed_by_implication += 1
            LOGGER.debug("    REMOVED | implied by IDs %s | SMT checks=%d", out_row["implied_by_source_dc_ids"], checked)
        else:
            accepted.append(idx)
            out_row["filter_status"] = "accepted"
            out_row["filter_rank"] = len(accepted)
            if unknown:
                out_row["filter_reason"] = "kept_conservatively_after_unknown"
            LOGGER.debug("    KEPT | rank=%d | SMT checks=%d unknown=%d", len(accepted), checked, unknown)
        if pos % max(5, (len(eligible) + 9) // 10) == 0 or pos == len(eligible):
            LOGGER.info("[%s] implication progress %d/%d | accepted=%d | removed=%d | checks=%d unknown=%d",
                        score, pos, len(eligible), len(accepted), removed_by_implication, checks_total, unknown_total)
    implication_sec = time.perf_counter() - logic_start
    kept_rows = [r for r in audit if r["filter_status"] == "accepted"]
    rejected_rows = [r for r in audit if r["filter_status"] != "accepted"]
    summary = dict(score_column=score, filtering_type=opts.filtering_type,
                   threshold_used="" if threshold is None else threshold,
                   individual_thresholds=json.dumps(thresholds, sort_keys=True),
                   gap_position="" if cut_index is None else cut_index,
                   gap_size="" if gap is None else gap,
                   input_dcs=len(rows), threshold_eligible=len(eligible),
                   threshold_removed=len(rows) - len(eligible),
                   implication_removed=removed_by_implication, accepted=len(accepted),
                   smt_checks=checks_total, smt_unknown=unknown_total,
                   runtime_threshold_seconds=threshold_sec,
                   runtime_implication_seconds=implication_sec,
                   runtime_score_filter_seconds=time.perf_counter() - started,
                   **{field: smt_timings.get(field, 0.0) for field in (
                       "runtime_smt_worker_prepare_cumulative_seconds",
                       "runtime_smt_solver_check_cumulative_seconds",
                       "runtime_smt_worker_cleanup_cumulative_seconds",
                       "runtime_smt_dispatch_seconds", "runtime_smt_future_wait_seconds",
                       "runtime_smt_group_generation_seconds", "runtime_smt_result_processing_seconds",
                       "runtime_smt_scheduling_measured_seconds", "runtime_smt_engine_wall_seconds")})
    return kept_rows, rejected_rows, audit, summary

