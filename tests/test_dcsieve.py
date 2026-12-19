import csv
import itertools
import json
import math
import operator
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from dcsieve import filter_core, filter_only, full_pipeline, histogram_backends, rank_core, rank_only

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "examples" / "toy.csv"
CONSTRAINTS = ROOT / "examples" / "constraints.txt"
OPERATORS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt,
             "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def csv_rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def cli(*args):
    result = subprocess.run([sys.executable, "-m", "dcsieve", *map(str, args)],
                            cwd=ROOT, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


def scalar_histogram(frame, dc, modes):
    expected = np.zeros(1 << len(dc.predicates), dtype=np.int64)
    for i, j in itertools.permutations(range(len(frame)), 2):
        mask = 0
        for bit, predicate in enumerate(dc.predicates):
            operands = (predicate.left, predicate.right)
            numeric = predicate.op in ("<", "<=", ">", ">=") and all(
                modes.get(o.column) == "numeric" if o.kind == "column"
                else isinstance(o.value, (int, float)) and not isinstance(o.value, bool)
                for o in operands)
            values = [
                frame.iloc[(i, j)[dc.sides[o.alias]]][o.column]
                if o.kind == "column" else o.value for o in operands
            ]
            if any(pd.isna(v) for v in values):
                continue
            a, b = map(float if numeric else str, values)
            if OPERATORS[predicate.op](a, b):
                mask |= 1 << bit
        expected[mask] += 1
    return expected


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.frame = pd.DataFrame({
            "A": ["red", "red", "blue", "green", None],
            "B": ["1", "2", "1", "3", "1"],
            "C": ["10", "2", "3", None, "10"],
            "Name": ["z", "a", "m", "a", "z"],
        })
        texts = [
            "!(t0.A == t1.A ^ t0.B != t1.B)",
            "!(t0.A == t1.A ^ t0.B <= t1.B ^ t0.C > t1.C)",
            "!(t0.B < t1.C ^ t0.A != t1.A)",
            "!(t0.Name < t1.Name ^ t0.B == t1.B)",
            "!(t0.A == 'red' ^ t1.B >= 2)",
        ]
        self.dcs = [rank_core.canonical_dc(rank_core.parse_dc(t, i, i))[1]
                    for i, t in enumerate(texts, 1)]
        self.modes = rank_core.infer_ordering_modes(self.frame, self.dcs)
        self.args = rank_only.build_parser().parse_args(
            ["--data", str(DATA), "--constraints", str(CONSTRAINTS),
             "--block-rows", "2", "--evidence-max-predicates", "4",
             "--evidence-max-patterns", "3"])

    def test_histograms_against_independent_pair_enumeration(self):
        expected = [scalar_histogram(self.frame, dc, self.modes) for dc in self.dcs]
        evaluator = rank_core.PairEvaluator(self.frame, self.dcs, 2, 1000, "auto", self.modes)
        for dc, hist in zip(self.dcs, expected):
            np.testing.assert_array_equal(evaluator.histogram(dc), hist)
            self.assertEqual(int(hist.sum()), 20)
        for backend in ("global_evidence", "indexed_evidence"):
            with self.subTest(backend=backend):
                self.args.histogram_backend = backend
                encoded, shared, indexed, stats = histogram_backends.prepare(
                    self.frame, self.dcs, self.args, self.modes)
                evidence = histogram_backends.EvidenceEvaluator(encoded, shared, indexed, self.args)
                for dc, hist in zip(self.dcs, expected):
                    np.testing.assert_array_equal(evidence.histogram(dc), hist)
                if backend == "global_evidence":
                    self.assertGreater(stats["global_evidence_groups"], 1)
                else:
                    self.assertGreater(len(indexed), 0)
                    self.assertLess(len(indexed), len(self.dcs))

    def test_text_equality_numeric_ordering_and_missing(self):
        frame = pd.DataFrame({"V": ["1", "01", "1.0", "2", "10", None]})
        dc = rank_core.canonical_dc(rank_core.parse_dc(
            "!(t0.V != t1.V ^ t0.V <= t1.V)", 1, 1))[1]
        for mode in ("numeric", "string"):
            with self.subTest(mode=mode):
                self.args.order_mode = mode
                modes = {"V": mode}
                evaluator = rank_core.PairEvaluator(frame, [dc], 2, 1000, mode, modes)
                expected = scalar_histogram(frame, dc, modes)
                np.testing.assert_array_equal(evaluator.histogram(dc), expected)
                for backend in ("global_evidence", "indexed_evidence"):
                    self.args.histogram_backend = backend
                    encoded, shared, indexed, _ = histogram_backends.prepare(frame, [dc], self.args, modes)
                    evidence = histogram_backends.EvidenceEvaluator(encoded, shared, indexed, self.args)
                    np.testing.assert_array_equal(evidence.histogram(dc), expected)
                if mode == "numeric":
                    numeric_counts = expected
                else:
                    self.assertFalse(np.array_equal(numeric_counts, expected))

        raw = rank_core.parse_dc("!(t0.V == t1.V ^ t0.V <= t1.V)", 1, 1)
        evaluator = rank_core.PairEvaluator(frame, [raw], 2, 1000, "numeric")
        eq, le = raw.predicates
        np.testing.assert_array_equal(evaluator.predicate_mask(eq, raw, 0, 1)[0],
                                      [True, False, False, False, False, False])
        np.testing.assert_array_equal(evaluator.predicate_mask(le, raw, 0, 1)[0],
                                      [True, True, True, True, True, False])

    def test_subset_supports(self):
        hist = np.array([2, 3, 5, 7], dtype=np.int64)
        np.testing.assert_array_equal(rank_core.subset_supports(hist, 2), [17, 10, 12, 7])


class ScoreTests(unittest.TestCase):
    def test_geometric_and_arithmetic_weights(self):
        values = (.8, .6, .4, .5)
        weights = (.3, .3, .3, .1)
        self.assertAlmostEqual(rank_core.weighted_geometric(values, weights),
                               math.prod(v ** w for v, w in zip(values, weights)))
        self.assertAlmostEqual(rank_core.weighted_arithmetic(values, weights), .59)
        self.assertEqual(rank_core.weighted_geometric((.8, 0., .4, .5), weights), 0.)

    def test_succinctness_original_operators(self):
        a = rank_core.parse_dc("!(t0.A < t1.A ^ t0.B < t1.B)", 1, 1)
        b = rank_core.parse_dc("!(t0.A < t1.A ^ t1.B > t0.B)", 2, 2)
        self.assertEqual(rank_core.canonical_dc(a)[0], rank_core.canonical_dc(b)[0])
        self.assertAlmostEqual(rank_core.symbol_succinctness(a), 4 / 5)
        self.assertAlmostEqual(rank_core.symbol_succinctness(b), 4 / 6)

    def test_zero_suppression(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)
            cli("rank", "--data", DATA, "--constraints", CONSTRAINTS, "--out", target)
            rows = csv_rows(target / "ranked_detailed.csv")
            self.assertTrue(any(float(row["CS"]) == 0 for row in rows))
            for row in rows:
                if float(row["CS"]) == 0:
                    self.assertEqual(float(row["PC"]), 0.)
                    self.assertEqual(float(row["SR"]), 0.)
                    self.assertEqual(float(row["combined_score"]), 0.)


class FilteringTests(unittest.TestCase):
    vals = [
        "!(t0.A == t1.A ^ t0.B != t1.B)",
        "!(t0.B == t1.B ^ t0.C != t1.C)",
        "!(t0.A == t1.A ^ t0.C != t1.C)",
    ]

    def test_gap_last_maximum(self):
        rows = [{"_scores": {"q": q}} for q in (0.75, 0.5, 0.25, 0.)]
        self.assertEqual(filter_core.calculate_gap(rows, "q"), (.25, 3, .25))
        self.assertEqual(filter_core.calculate_gap([rows[-1]], "q"), (None, None, 0.))

    def test_implication_requires_two_premises(self):
        dcs = [filter_core.parse_dc(t) for t in self.vals]
        worker = filter_core.SMTWorker(dcs, filter_core.ColumnTypes(dcs, {}, "numeric").kinds, 10000)
        self.assertEqual(worker.check(2, (0,))[0], "not_implied")
        self.assertEqual(worker.check(2, (1,))[0], "not_implied")
        self.assertEqual(worker.check(2, (0, 1))[0], "implied")

    def test_filtering_h_and_parallel_workers(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            ranking = temp / "input.csv"
            with ranking.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(("dc_id", "constraint", "combined_score"))
                writer.writerows((i, text, score) for i, (text, score) in
                                 enumerate(zip(self.vals, [.9, .8, .7]), 1))
            for h, count in [(0, 3), (1, 3), (2, 2)]:
                for kind in ("threading", "multiprocessing"):
                    with self.subTest(h=h, workers_type=kind):
                        out = temp / f"h{h}_{kind}"
                        cli("filter", "--ranking", ranking, "--filtering-type", "none",
                            "--h", h, "--workers", 2, "--workers-type", kind, "--out", out)
                        self.assertEqual(len(csv_rows(out / "filtered.csv")), count)
                        if h == 2:
                            row = csv_rows(out / "removed.csv")[0]
                            self.assertEqual(row["dc_id"], "3")
                            self.assertEqual(row["implied_by_source_dc_ids"], "1,2")

    def test_string_ordering_with_numeric_literals_uses_string_sort(self):
        dcs = [filter_core.parse_dc("!(t0.A < 2 ^ t1.A > 1)")]
        self.assertEqual(filter_core.ColumnTypes(dcs, {}, "string").kinds, {"A": "string"})
        self.assertEqual(filter_core.ColumnTypes(dcs, {}, "numeric").kinds, {"A": "real"})
        worker = filter_core.SMTWorker(dcs, {"A": "string"}, 10000)
        p = dcs[0].predicates[0]
        solver = worker.z3.Solver(ctx=worker.ctx)
        solver.add(worker.variable(0, "A") == worker.z3.StringVal("10", ctx=worker.ctx))
        solver.add(worker.predicate(p, dcs[0], False))
        self.assertEqual(solver.check(), worker.z3.sat)

    def test_unknown_kept_conservatively(self):
        class UnknownEngine:
            def find_witness(self, *unused):
                return None, 1, 1, {}
        records = [{"_source_pos": i, "_raw": {"dc_id": str(i+1), "constraint": t},
                    "_scores": {"q": 0.8 - 0.1*i}} for i, t in enumerate(self.vals[:2])]
        options = SimpleNamespace(filtering_type="none", h=2, group_strategy="maximal",
                                  verbose=0)
        kept, removed, audit, summary = filter_core.run_filter(records, "q", options, {}, UnknownEngine())
        self.assertEqual(len(kept), 2)
        self.assertEqual(len(removed), 0)
        self.assertEqual(kept[1]["filter_reason"], "kept_conservatively_after_unknown")
        self.assertEqual(summary["smt_unknown"], 1)


class RegressionTests(unittest.TestCase):
    def assert_reference(self, output):
        actual = csv_rows(output / "ranked.csv")
        expected = csv_rows(ROOT / "tests" / "fixtures" / "q4_reference.csv")
        self.assertEqual([r["dc_id"] for r in actual], [r["dc_id"] for r in expected])
        self.assertEqual(len(csv_rows(output / "single_predicate.csv")), 1)
        for a, e in zip(actual, expected):
            for name in ("PC", "SR", "confidence", "succinctness", "combined_score"):
                self.assertAlmostEqual(float(a[name]), float(e[name]), places=9)
            self.assertNotIn("combined_geometric_pc_sr_confidence_succinctness", a)

    def test_reference_across_backends_and_worker_modes(self):
        with tempfile.TemporaryDirectory() as temp:
            for backend, workers, worker_type in [
                ("per_dc", 1, "multiprocessing"),
                ("global_evidence", 1, "multiprocessing"),
                ("global_evidence", 2, "multiprocessing"),
                ("global_evidence", 2, "threading"),
                ("indexed_evidence", 2, "multiprocessing"),
            ]:
                with self.subTest(backend=backend, workers=workers, worker_type=worker_type):
                    out = Path(temp) / f"{backend}_{workers}_{worker_type}"
                    cli("rank", "--data", DATA, "--constraints", CONSTRAINTS,
                        "--histogram-backend", backend, "--workers", workers,
                        "--workers-type", worker_type, "--all-scores", "--out", out)
                    self.assert_reference(out)
                    for row in csv_rows(out / "ranked.csv"):
                        self.assertAlmostEqual(float(row[rank_core.MEAN4]),
                            sum(float(row[n]) * w for n, w in zip(
                            ("PC", "SR", "confidence", "succinctness"), rank_core.Q4_WEIGHTS)))
                        self.assertAlmostEqual(float(row[rank_core.GEO3]), math.prod(
                            float(row[n])**(1/3) for n in ("PC", "SR", "confidence")))

    def test_ablation_exports(self):
        with tempfile.TemporaryDirectory() as temp:
            base, extra = Path(temp) / "base", Path(temp) / "extra"
            args = ("rank", "--data", DATA, "--constraints", CONSTRAINTS)
            cli(*args, "--out", base)
            cli(*args, "--out", extra, "--all-scores")
            for filename in ("ranked.csv", "ranked_detailed.csv"):
                original, rows = csv_rows(base / filename), csv_rows(extra / filename)
                self.assertEqual([(r["dc_id"], r["combined_score"]) for r in original],
                                 [(r["dc_id"], r["combined_score"]) for r in rows])
                for r in rows:
                    pc, sr, conf, succ = (float(r[k]) for k in
                                          ("PC", "SR", "confidence", "succinctness"))
                    expected = {"no_pc": (sr * conf * succ) ** (1 / 3),
                                "no_sr": (pc * conf * succ) ** (1 / 3),
                                "no_confidence": (pc * sr * succ) ** (1 / 3),
                                "no_pc_sr": math.sqrt(conf * succ)}
                    for name, value in expected.items():
                        self.assertNotIn(name, original[0])
                        self.assertAlmostEqual(float(r[name]), value)

    def test_optional_dc_length_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            data, constraints = temp / "wide.csv", temp / "wide.txt"
            names = [f"C{i}" for i in range(21)]
            data.write_text(",".join(names) + "\n" + ("0," * 20 + "0\n") * 2)
            constraints.write_text("!(" + " ^ ".join(f"t0.{c} == t1.{c}" for c in names) + ")\n")
            out = temp / "ranked"
            cli("rank", "--data", data, "--constraints", constraints, "--mc-draws", 100,
                "--evidence-max-predicates", 4, "--out", out)
            rows = csv_rows(out / "ranked_detailed.csv")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["predicate_count"], "21")
            self.assertEqual(rows[0]["violation_pairs"], "2")
            settings = json.loads((out / "run_settings.json").read_text())
            self.assertIsNone(settings["max_predicates"])
            self.assertNotIn("combined_geometric_pc_sr_confidence_succinctness", rows[0])
            result = subprocess.run([sys.executable, "-m", "dcsieve", "rank",
                                     "--data", str(data), "--constraints", str(constraints),
                                     "--max-predicates", "20", "--out", str(temp / "limited")],
                                    cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("DC exceeds --max-predicates 20", result.stderr)

    def test_end_to_end_and_compatibility(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "run"
            cli("run", "--data", DATA, "--constraints", CONSTRAINTS,
                "--all-scores", "--score-column", "geo4", "--out", out)
            self.assert_reference(out / "ranking")
            kept = csv_rows(out / "filtering" / "filtered.csv")
            self.assertEqual([r["dc_id"] for r in kept], ["1", "2"])
            self.assertTrue((out / "runtime.json").is_file())
            for script in ("rank_only.py", "filter_only.py", "full_pipeline.py"):
                result = subprocess.run([sys.executable, str(ROOT / script), "--help"],
                                        cwd=ROOT, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_experiment_defaults(self):
        inputs = ["--data", str(DATA), "--constraints", str(CONSTRAINTS)]
        rank = rank_only.build_parser().parse_args(inputs)
        run = full_pipeline.build_parser().parse_args(inputs)
        filtering = filter_only.build_parser().parse_args(["--ranking", "ranked.csv"])
        for opts in (rank, run):
            self.assertEqual(opts.sample_rows, 30_000)
            self.assertEqual(opts.sample_type, "random")
        for opts in (filtering, run):
            self.assertEqual(opts.smt_timeout_ms, 10_000)
            self.assertEqual(opts.h, 2)

    def test_auto_typing_and_resolved_names(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            data = temp / "data.csv"
            data.write_text("Category (string),Amount\na,1\na,2\nb,3\nb,4\nc,mixed\n")
            dcs = temp / "dc.txt"
            dcs.write_text("!(t0.category == t1.Category ^ t0.amount < t1.Amount)\n"
                           "!(t0.category == t1.Category ^ t0.amount > t1.Amount)\n")
            for sample, expected in [(4, "real"), (0, "string")]:
                with self.subTest(sample=sample):
                    out = temp / f"run{sample}"
                    cli("run", "--data", data, "--constraints", dcs, "--sample-rows", sample,
                        "--sample-type", "top", "--mc-draws", 1000, "--filtering-type", "none",
                        "--out", out)
                    metadata = json.loads((out / "filtering" / "run_settings.json").read_text())
                    self.assertEqual(metadata["effective_column_types"]["Amount"], expected)
                    self.assertNotIn("amount", metadata["effective_column_types"])
                    self.assertEqual(metadata["effective_column_types"]["Category (string)"], "string")
                    self.assertEqual(len(csv_rows(out / "filtering" / "filtered.csv")), 1)
                    separate = temp / f"filter{sample}"
                    cli("filter", "--ranking", out / "ranking" / "ranked.csv",
                        "--filtering-type", "none", "--out", separate)
                    self.assertEqual([r["dc_id"] for r in csv_rows(separate / "filtered.csv")],
                                     [r["dc_id"] for r in csv_rows(out / "filtering" / "filtered.csv")])


if __name__ == "__main__":
    unittest.main()
