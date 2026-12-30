"""Reproduce the clean NCVoter result (FastADC epsilon = 0.01) in Section 5.2."""
import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from constraints.download_golden_dcs import download_verified
from data.download_datasets import download, prepare_dataset

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = "constraints_ncvoter.zip"
RELEASE = "https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/"
MEMBER = "ncvoter/clean/fastadc_10-2.txt"


def read_candidates(archive):
    sums = (ROOT / "constraints" / "SHA256SUMS").read_text(encoding="ascii")
    expected = {name: digest for digest, name in (line.split() for line in sums.splitlines())}
    if hashlib.sha256(archive.read_bytes()).hexdigest() != expected[ARCHIVE]:
        raise ValueError(f"{ARCHIVE}: SHA-256 mismatch")
    with ZipFile(archive) as source:
        return source.read(MEMBER)


def check_result(metrics):
    expected = {"discovered_total": 518, "ranked_candidates": 512, "G": 8, "G_f": 6,
                "AP": 1.0, "last_golden_rank": 6}
    filtered = {"output_size": 7, "direct_goldens": 6, "precision": 6/7, "recall": 1.0}
    for actual, reference in ((metrics, expected), (metrics["filtering"], filtered)):
        for key, target in reference.items():
            if actual.get(key) != target:
                raise ValueError(f"{key}: expected {target}, observed {actual.get(key)}")


def reproduce(out):
    if out.exists():
        raise FileExistsError(f"{out} already exists. Choose a fresh directory with --out.")
    datasets = ROOT / "data" / "datasets"
    prepare_dataset("ncvoter", datasets)
    data = datasets / "ncvoter" / "ncvoter_top_15000.csv"
    goldens = download_verified("ncvoter")
    with TemporaryDirectory() as tmp:
        archive = Path(tmp) / ARCHIVE
        download(RELEASE + ARCHIVE, archive)
        candidates = read_candidates(archive)

    out.mkdir(parents=True)
    inputs = out / "inputs"
    inputs.mkdir()
    discovered = inputs / "fastadc_10-2.txt"
    golden = inputs / "ncvoter_holoclean.txt"
    discovered.write_bytes(candidates)
    golden.write_bytes(goldens)

    print("Scoring 15,000 rows and filtering the ranked DCs...", flush=True)
    subprocess.run([sys.executable, "-m", "dcsieve", "run", "--data", data,
                    "--constraints", discovered, "--sample-rows", "0",
                    "--ranking-workers", "4", "--out", out], check=True)
    results = out / "evaluation"
    subprocess.run([sys.executable, "-m", "experiments.evaluate_goldens",
                    "--constraints", discovered, "--goldens", golden,
                    "--ranking", out / "ranking" / "ranked.csv",
                    "--audit", out / "filtering" / "audit.csv", "--out", results], check=True)
    report = results / "metrics.json"
    check_result(json.loads(report.read_text(encoding="utf-8")))
    print(f"PASS: 512 ranked, last golden at 6, 7 retained including all 6 discovered goldens.\n{report}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("outputs/ncvoter_check"),
                        help="New results directory (default: outputs/ncvoter_check)")
    args = parser.parse_args()
    try:
        reproduce(args.out)
    except (OSError, ValueError, BadZipFile, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"NCVoter check failed: {exc}") from exc


if __name__ == "__main__":
    main()
