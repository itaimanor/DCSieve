#!/usr/bin/env python3
"""Download the benchmark datasets from their upstream research artifacts."""

import argparse
import csv
import hashlib
import re
from pathlib import Path
import shutil
import tempfile
from urllib.request import urlopen

MARTIN = "https://raw.githubusercontent.com/NoSocAlgroc/DCValidity/master/datasets/"
UNICLEAN = (
    "https://raw.githubusercontent.com/qzkinhit/UniClean-bench-Result/main/"
    "datasets_and_rules/original_datasets/"
)

# Filename, number of data rows, number of attributes.
DATASETS = {
    "airport": ("airport.csv", 55_113, 11),
    "flight": ("flights.csv", 499_308, 20),
    "food": ("food.csv", 200_000, 16),
    "hospital": ("Hospital.csv", 114_919, 15),
    "ncvoter": ("ncvoter.csv", 675_000, 15),
    "tax": ("tax500k.csv", 499_999, 15),
}
REPAIR = {"flight-short": ("2_flights", 2_376, 7),
          "hospital-1k": ("1_hospital", 1_000, 19)}

# Preserve the column order of the Hospital-1k files used in our experiments.
HOSPITAL_CLEAN = (
    "ProviderNumber HospitalName HospitalOwner City PhoneNumber State Address1 "
    "Address2 Address3 ZipCode CountyName EmergencyService Condition MeasureName "
    "HospitalType MeasureCode Stateavg Score Sample"
).split()
HOSPITAL_DIRTY = (
    "ProviderNumber HospitalName Address1 Address2 Address3 City State ZipCode "
    "CountyName PhoneNumber HospitalType HospitalOwner EmergencyService Condition "
    "MeasureCode MeasureName Score Sample Stateavg"
).split()


def download(url, path):
    print(f"Downloading {url}", flush=True)
    with urlopen(url, timeout=180) as response, path.open("wb") as output:
        shutil.copyfileobj(response, output)


def prepare_csv(source, destination, rows, columns, *, prefix=None, header=None,
                errors="strict", normalize_ncvoter=False):
    """Validate dimensions, preserving field values and row order."""
    with source.open(encoding="utf-8-sig", errors=errors, newline="") as src, destination.open(
        "w", encoding="utf-8", newline=""
    ) as dst:
        reader = csv.reader(src)
        writer = csv.writer(dst)
        original_header = next(reader)
        if header is None:
            header = original_header
        elif set(original_header) != set(header) | {"index"}:
            raise ValueError(f"Unexpected Hospital-1k schema: {source.name}")
        if len(header) != columns or len(set(original_header)) != len(original_header):
            raise ValueError(f"Unexpected number of columns: {source.name}")
        indices = [original_header.index(name) for name in header]
        if normalize_ncvoter:
            header = [re.sub(r"\((String|Integer)\)$", "", name) for name in header]
            if header != "c1 c3 c4 c13 c14 c26 c41 c42 c43 c44 c45 c48 c50 c90 c91".split():
                raise ValueError("Unexpected NCVoter schema")
        writer.writerow(header)
        count = 0
        for count, row in enumerate(reader, 1):
            if len(row) != len(original_header):
                raise ValueError(f"Invalid field count: {source.name}, row {count}")
            if normalize_ncvoter:
                # Match the historical NCVoter preparation: only addresses
                # containing malformed characters lose their two-character suffix.
                if "\ufffd" in row[5]:
                    row[5] = row[5][:-2]
            if prefix is None or count <= prefix:
                writer.writerow([row[i] for i in indices])
        if count != rows:
            raise ValueError(f"{source.name}: expected {rows} rows, got {count}")


def verify_ncvoter(full, prefix):
    # Reference checksums for the actual experimental CSVs.
    references = (
        (full, "207f85f88c38d5d7ad2256567483d755c89ad5b59038f9dc6c4e3e99926c2b3e"),
        (prefix, "fd1904ab6807a8753b843c9ee6c9d06214fdba92ced28b456d4968a27304268f"),
    )
    for path, expected in references:
        digest = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        actual = digest.hexdigest()
        if actual == expected:
            print(f"Verified experimental reference: {path.name}")
        else:
            raise ValueError(f"{path.name} differs from the experimental reference "
                             f"(SHA-256: {actual}). No files have been replaced.")


def prepare_dataset(name, root, *, overwrite=False):
    target = root / name
    target.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=target) as directory:
        temp = Path(directory)
        if name in DATASETS:
            filename, rows, columns = DATASETS[name]
            full = temp / filename
            prefix = temp / f"{Path(filename).stem}_top_15000.csv"
            if name == "ncvoter":
                # The experimental CSV was normalized to UTF-8, replacing
                # malformed source bytes with U+FFFD.
                raw = temp / "source_ncvoter.csv"
                download(MARTIN + filename, raw)
                print("Normalizing NCVoter to match the experimental files")
                prepare_csv(raw, full, rows, columns, errors="replace",
                            normalize_ncvoter=True)
            else:
                download(MARTIN + filename, full)
            prepare_csv(full, prefix, rows, columns, prefix=15_000)
            if name == "ncvoter":
                verify_ncvoter(full, prefix)
            prepared = [full, prefix]
        else:
            folder, rows, columns = REPAIR[name]
            prepared = []
            for condition in ("clean", "dirty"):
                filename = f"{condition}_index.csv"
                source = temp / f"source_{filename}"
                download(f"{UNICLEAN}{folder}/{filename}", source)
                header = None
                if name == "hospital-1k":
                    filename = "hospital_clean.csv" if condition == "clean" else "dirty.csv"
                    header = HOSPITAL_CLEAN if condition == "clean" else HOSPITAL_DIRTY
                dest = temp / filename
                prepare_csv(source, dest, rows, columns, header=header)
                prepared.append(dest)

        for path in prepared:
            destination = target / path.name
            if destination.exists() and not overwrite:
                print(f"Keeping existing file: {destination}")
            else:
                path.replace(destination)
                print(f"Saved {destination}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    names = [*DATASETS, *REPAIR]
    parser.add_argument("--datasets", nargs="+", choices=names, default=names,
                        help="Datasets to prepare (default: all except COMPAS)")
    parser.add_argument("--out", type=Path,
                        default=Path(__file__).resolve().parent / "datasets")
    parser.add_argument("--overwrite", action="store_true",
                        help="Replace existing files after validation")
    args = parser.parse_args()

    for name in dict.fromkeys(args.datasets):
        prepare_dataset(name, args.out, overwrite=args.overwrite)


if __name__ == "__main__":
    main()
