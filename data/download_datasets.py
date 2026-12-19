#!/usr/bin/env python3
"""Download the benchmark datasets from their upstream research artifacts."""

import argparse
import csv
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


def prepare_csv(source, destination, rows, columns, *, prefix=None, header=None):
    """Validate dimensions, preserving field values and row order."""
    with source.open(encoding="utf-8-sig", newline="") as src, destination.open(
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
        writer.writerow(header)
        count = 0
        for count, row in enumerate(reader, 1):
            if len(row) != len(original_header):
                raise ValueError(f"Invalid field count: {source.name}, row {count}")
            if prefix is None or count <= prefix:
                writer.writerow([row[i] for i in indices])
        if count != rows:
            raise ValueError(f"{source.name}: expected {rows} rows, got {count}")


def prepare_dataset(name, root):
    target = root / name
    target.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=target) as directory:
        temp = Path(directory)
        if name in DATASETS:
            filename, rows, columns = DATASETS[name]
            full = temp / filename
            prefix = temp / f"{Path(filename).stem}_top_15000.csv"
            download(MARTIN + filename, full)
            prepare_csv(full, prefix, rows, columns, prefix=15_000)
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
            if destination.exists():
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
    args = parser.parse_args()

    for name in dict.fromkeys(args.datasets):
        prepare_dataset(name, args.out)


if __name__ == "__main__":
    main()
