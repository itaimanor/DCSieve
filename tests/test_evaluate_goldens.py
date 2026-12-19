import csv
import math
import tempfile
import unittest
from pathlib import Path

from experiments.evaluate_goldens import evaluate


A = "t1&t2&EQ(t1.Group,t2.Group)&IQ(t1.Label,t2.Label)"
B = "t1&t2&EQ(t1.Group,t2.Group)&EQ(t1.Other,t2.Other)&IQ(t1.Label,t2.Label)"
C = "t1&t2&EQ(t1.Other,t2.Other)&IQ(t1.Label,t2.Label)"
MISSING = "t1&t2&EQ(t1.Label,t2.Label)&IQ(t1.Group,t2.Group)"
SINGLE = "t1&t2&IQ(t1.Label,t2.Label)"
# B is implied by A, but the two are not equivalent.
REORDERED_B = "t0&t1&IQ(t1.Label,t0.Label)&EQ(t1.Other,t0.Other)&EQ(t1.Group,t0.Group)"


class GoldenEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.constraints = self.root / "constraints.txt"
        self.goldens = self.root / "goldens.txt"
        self.ranking = self.root / "ranked.csv"
        self.audit = self.root / "audit.csv"
        self.constraints.write_text("\n".join([A, C, B, SINGLE]), encoding="utf-8")
        self.goldens.write_text("\n".join([REORDERED_B, A, MISSING, SINGLE]), encoding="utf-8")
        self.rank_rows = [
            dict(dc_id=1, constraint=A, combined_score=.9),
            dict(dc_id=2, constraint=C, combined_score=.8),
            dict(dc_id=3, constraint=B, combined_score=.7),
        ]
        self.write_csv(self.ranking, self.rank_rows)
        self.audit_rows = [
            dict(row, filter_score_column="combined_score", filter_score_value=row["combined_score"],
                 filter_status=status, implied_by_source_dc_ids=witness, implication_unknown=0)
            for row, status, witness in zip(self.rank_rows,
                ["accepted", "threshold_removed", "implication_removed"], ["", "", "1"])
        ]
        # The audit below is a fixture for the evaluator; its statuses are not solver output.
        self.write_csv(self.audit, self.audit_rows)

    def write_csv(self, path, rows):
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    def test_metrics_and_implication(self):
        m, details = evaluate(self.constraints, self.goldens, self.ranking, audit=self.audit)
        self.assertEqual((m["discovered_total"], m["ranked_candidates"], m["G"], m["G_f"]),
                         (4, 3, 3, 2))
        self.assertAlmostEqual(m["AP"], (1 + 2 / 3) / 2)
        self.assertEqual(m["last_golden_rank"], 3)
        self.assertEqual(m["P@2"], .5)
        self.assertIsNone(m["P@5"])
        self.assertAlmostEqual(m["nDCG@3"], (1 + 1 / math.log2(4)) / (1 + 1 / math.log2(3)))
        self.assertEqual(m["filtering"]["recall"], .5)
        self.assertEqual(m["filtering"]["implied_recall"], 1.)
        self.assertEqual(m["filtering"]["precision"], 1.)
        self.assertEqual([d["filter_status"] for d in details],
                         ["implication_removed", "accepted", "not_discovered"])

    def test_missing_candidate(self):
        self.write_csv(self.ranking, self.rank_rows[:2])
        with self.assertRaisesRegex(ValueError, "incomplete candidate set"):
            evaluate(self.constraints, self.goldens, self.ranking)

    def test_invalid_witness(self):
        self.audit_rows[2]["implied_by_source_dc_ids"] = "2"
        self.write_csv(self.audit, self.audit_rows)
        with self.assertRaisesRegex(ValueError, "Invalid recorded implication witness"):
            evaluate(self.constraints, self.goldens, self.ranking, audit=self.audit)

    def test_no_discovered_goldens(self):
        self.goldens.write_text(MISSING, encoding="utf-8")
        m, _ = evaluate(self.constraints, self.goldens, self.ranking, audit=self.audit)
        self.assertEqual(m["G_f"], 0)
        self.assertIsNone(m["AP"])
        self.assertIsNone(m["filtering"]["recall"])
        self.assertIsNone(m["filtering"]["implied_recall"])

    def test_attribute_capitalization(self):
        self.goldens.write_text(A.replace("Group", "group"), encoding="utf-8")
        m, _ = evaluate(self.constraints, self.goldens, self.ranking)
        self.assertEqual(m["G_f"], 1)


if __name__ == "__main__":
    unittest.main()
