#!/usr/bin/env python3
"""Download the benchmark datasets and verify their experimental contents."""

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path
import shutil
import tempfile
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
REFERENCES = json.loads((HERE / "reference_datasets.json").read_text(encoding="utf-8"))
MARTIN = "https://raw.githubusercontent.com/NoSocAlgroc/DCValidity/master/datasets/"
UNICLEAN = (
    "https://raw.githubusercontent.com/qzkinhit/UniClean-bench-Result/main/"
    "datasets_and_rules/original_datasets/"
)
REPAIR = {"flight-short": "2_flights", "hospital-1k": "1_hospital"}
TYPE_SUFFIX = re.compile(r"\((?:String|Integer|Double|Long|Float|Boolean|Date)\)$")
HOSPITAL_SOURCE_SUFFIX = "cream \ufffdC not a razor)"
HOSPITAL_REFERENCE_SUFFIX = "cream \ufffd\ufffd\ufffdC not a "


def download(url, path):
    print(f"Downloading {url}", flush=True)
    with urlopen(url, timeout=180) as response, path.open("wb") as output:
        shutil.copyfileobj(response, output)


def column_indices(original, expected, dataset):
    if len(set(original)) != len(original):
        raise ValueError("Duplicate input column names")
    if original == expected:
        return list(range(len(expected)))
    if dataset == "hospital-1k" and (set(original) == set(expected)
                                     or set(original) == set(expected) | {"index"}):
        return [original.index(name) for name in expected]
    if dataset not in REPAIR:
        stripped = [TYPE_SUFFIX.sub("", name) for name in original]
        if dataset == "tax":
            names = {"FName": "Fname", "LName": "Lname"}
            stripped = [names.get(name, name) for name in stripped]
        if stripped == expected or original == [TYPE_SUFFIX.sub("", name) for name in expected]:
            return list(range(len(expected)))
    raise ValueError(f"Unexpected schema for {dataset}: {original}")


def prepare_csv(source, destination, reference, dataset, *, normalize_source=False,
                prefix=None):
    """Prepare an input CSV in the historical schema and row order."""
    errors = "replace" if normalize_source and dataset in {"ncvoter", "hospital"} else "strict"
    with source.open(encoding="utf-8-sig", errors=errors, newline="") as src, destination.open(
        "w", encoding="utf-8", newline=""
    ) as dst:
        reader = csv.reader(src)
        writer = csv.writer(dst)
        original_header = next(reader)
        header = reference["header"]
        indices = column_indices(original_header, header, dataset)
        writer.writerow(header)
        count = 0
        for count, row in enumerate(reader, 1):
            if len(row) != len(original_header):
                raise ValueError(f"Invalid field count: {source.name}, row {count}")
            values = [row[i] for i in indices]
            if normalize_source:
                if dataset == "ncvoter":
                    # Historical preparation truncates malformed c26 addresses.
                    if "\ufffd" in values[5]:
                        values[5] = values[5][:-2]
                elif dataset == "hospital":
                    # Match the single historical malformed Measure Name value.
                    i = header.index("Measure Name")
                    if values[i].endswith(HOSPITAL_SOURCE_SUFFIX):
                        values[i] = (values[i][:-len(HOSPITAL_SOURCE_SUFFIX)]
                                     + HOSPITAL_REFERENCE_SUFFIX)
                elif dataset == "tax":
                    # Restore the historical experimental CSV representation.
                    if values[0] == "True":
                        values[0] = "TRUE"
                    values[3] = values[3].lstrip()
                    if values[7].isdigit():
                        values[7] = values[7].lstrip("0") or "0"
                    if values[11].endswith(".0"):
                        values[11] = values[11][:-2]
            if prefix is None or count <= prefix:
                writer.writerow(values)
        expected_rows = reference["rows"] if prefix is None else prefix
        if (prefix is None and count != expected_rows) or (prefix is not None and count < expected_rows):
            raise ValueError(f"{source.name}: insufficient or unexpected row count {count}")


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify(path, reference, *, allow_original=False):
    if not path.is_file():
        raise ValueError(f"Missing file: {path}")
    actual = sha256(path)
    accepted = {reference["sha256"]}
    if allow_original:
        accepted.add(reference["original_sha256"])
    if actual not in accepted:
        raise ValueError(f"{path}: SHA-256 mismatch\n"
                         f"  actual:   {actual}\n"
                         f"  expected: {reference['sha256']}")
    print(f"Verified experimental reference: {path}", flush=True)


def prepare_dataset(name, root, *, overwrite=False):
    refs = REFERENCES[name]
    target = root / name
    target.mkdir(parents=True, exist_ok=True)

    # Existing copies must pass reference checks before they can be reused.
    if not overwrite:
        for reference in refs:
            path = target / reference["name"]
            if path.exists():
                try:
                    verify(path, reference, allow_original=True)
                except ValueError as exc:
                    raise ValueError(f"{exc}\nRun with --datasets {name} --overwrite to prepare fresh files.") from exc
        if all((target / r["name"]).is_file() for r in refs):
            return

    with tempfile.TemporaryDirectory(dir=target) as directory:
        temp = Path(directory)
        if name not in REPAIR:
            full_ref, prefix_ref = refs
            source = temp / "upstream.csv"
            full = temp / full_ref["name"]
            prefix = temp / prefix_ref["name"]
            download(MARTIN + full_ref["name"], source)
            prepare_csv(source, full, full_ref, name, normalize_source=True)
            prepare_csv(full, prefix, prefix_ref, name, prefix=prefix_ref["rows"])
        else:
            for condition, reference in zip(("clean", "dirty"), refs):
                source = temp / f"source_{condition}.csv"
                download(f"{UNICLEAN}{REPAIR[name]}/{condition}_index.csv", source)
                prepare_csv(source, temp / reference["name"], reference, name)

        # Validate the complete dataset's outputs before replacing any local file.
        for reference in refs:
            verify(temp / reference["name"], reference)

        for reference in refs:
            destination = target / reference["name"]
            if destination.exists() and not overwrite:
                print(f"Keeping verified file: {destination}")
            else:
                (temp / reference["name"]).replace(destination)
                print(f"Saved {destination}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    names = list(REFERENCES)
    parser.add_argument("--datasets", nargs="+", choices=names, default=names,
                        help="Datasets to prepare (default: all except COMPAS)")
    parser.add_argument("--out", type=Path, default=HERE / "datasets")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--overwrite", action="store_true",
                      help="Replace existing files only after reference verification")
    mode.add_argument("--verify-only", action="store_true",
                      help="Check local files without downloading or modifying them")
    args = parser.parse_args()
    failures = 0
    for name in dict.fromkeys(args.datasets):
        if args.verify_only:
            for reference in REFERENCES[name]:
                try:
                    verify(args.out / name / reference["name"], reference, allow_original=True)
                except ValueError as exc:
                    print(f"ERROR: {exc}")
                    failures += 1
        else:
            try:
                prepare_dataset(name, args.out, overwrite=args.overwrite)
            except (ValueError, OSError, csv.Error) as exc:
                print(f"ERROR preparing {name}: {exc}")
                failures += 1
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
