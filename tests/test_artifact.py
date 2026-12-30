"""Offline checks for the two examples in the README."""
import csv
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from experiments import reproduce_ncvoter as ncvoter

ROOT = Path(__file__).resolve().parents[1]


def rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class ReadmeTests(unittest.TestCase):
    def test_toy_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            toy, logic = Path(tmp) / "toy", Path(tmp) / "logic"
            cli = [sys.executable, "-m", "dcsieve"]
            subprocess.run([*cli, "run", "--data", "examples/toy.csv",
                            "--constraints", "examples/constraints.txt", "--out", toy],
                           cwd=ROOT, check=True, capture_output=True, timeout=90)
            ranking = toy / "ranking" / "ranked.csv"
            self.assertEqual(len(rows(ranking)), 6)
            singles = rows(toy / "ranking" / "single_predicate.csv")
            self.assertEqual([r["dc_id"] for r in singles], ["7"])
            audit = rows(toy / "filtering" / "audit.csv")
            self.assertEqual([r["filter_status"] for r in audit],
                             ["accepted"] * 2 + ["threshold_removed"] * 4)
            kept = (toy / "filtering" / "filtered.txt").read_text(encoding="utf-8")
            self.assertEqual(kept.splitlines(), [r["constraint"] for r in audit[:2]])

            subprocess.run([*cli, "filter", "--ranking", ranking, "--filtering-type",
                            "none", "--h", "1", "--out", logic], cwd=ROOT,
                           check=True, capture_output=True, timeout=90)
            self.assertEqual(len(rows(logic / "filtered.csv")), 5)
            removed = rows(logic / "removed.csv")
            self.assertEqual([(r["dc_id"], r["filter_status"], r["implied_by_source_dc_ids"])
                              for r in removed], [("3", "implication_removed", "1")])

    def test_ncvoter_checks_the_result(self):
        metrics = {"discovered_total": 518, "ranked_candidates": 512, "G": 8, "G_f": 6,
                   "last_golden_rank": 6, "AP": 1.0,
                   "filtering": {"output_size": 7, "direct_goldens": 6,
                                 "precision": 6 / 7, "recall": 1.0}}
        ncvoter.check_result(metrics)
        with self.assertRaisesRegex(ValueError, "ranked_candidates"):
            ncvoter.check_result(dict(metrics, ranked_candidates=518))
        metrics["filtering"]["direct_goldens"] = 5
        with self.assertRaisesRegex(ValueError, "direct_goldens"):
            ncvoter.check_result(metrics)

    def test_ncvoter_verifies_archive_before_reading(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ncvoter, "ROOT", Path(tmp)):
            archive = Path(tmp) / ncvoter.ARCHIVE
            with ZipFile(archive, "w") as z:
                z.writestr(ncvoter.MEMBER, b"intended input")
                z.writestr("other.txt", b"ignore")
            manifest = Path(tmp) / "constraints" / "SHA256SUMS"
            manifest.parent.mkdir()
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            manifest.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
            self.assertEqual(ncvoter.read_candidates(archive), b"intended input")
            archive.write_bytes(b"changed download")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                ncvoter.read_candidates(archive)

    def test_ncvoter_refuses_existing_output_before_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileExistsError):
                ncvoter.reproduce(Path(tmp))


if __name__ == "__main__":
    unittest.main()
