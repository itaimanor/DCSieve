#!/usr/bin/env python3
"""Download Martin et al.'s golden DCs in the HoloClean format."""
import argparse
import hashlib
import re
from pathlib import Path
from urllib.request import urlopen

SOURCE = (
    "https://raw.githubusercontent.com/NoSocAlgroc/DCValidity/"
    "62956995ba24553cf72d9ba9a6799d6513ce9723/goldenDCs/"
)
# Original upstream filename, number of DCs, and SHA-256 of the converted file (LF).
REFERENCES = {
    "airport": (2, "b5ae164f5d1d2fda59c67e8886f16d79c36585d7f2134b768c40c419f8f9c714"),
    "flights": (61, "8cb4e4b4d99642bcaa0036542f5353be99fc975ce14bd651e12d3dbd93c4b14c"),
    "food": (8, "f187cf8158b0a8211121e9f1fa072a9be067721661c03beb8b9aa03dba5f1e27"),
    "Hospital": (35, "9d007402497739310e35a268252912916096efb6bd249e9aadc64965a4818278"),
    "ncvoter": (10, "b92bb7579ed65a9ced281e9dde6cde2e2ec2dd8a4f55d68e81182932afc78aa1"),
    "tax500k": (17, "bc5facc2d634b84be427de806155b92a18864e6631725fe7dcdd3469271c35ae"),
}
OPERATORS = {"==": "EQ", "<>": "IQ", "<": "LT", ">": "GT",
             "<=": "LTE", ">=": "GTE"}
PREDICATE = re.compile(
    r"t([01])\.(.+?)\((?:String|Integer|Double)\)\s*"
    r"(==|<>|<=|>=|<|>)\s*"
    r"t([01])\.(.+?)\((?:String|Integer|Double)\)"
)


def convert(source):
    result = []
    for line in source.splitlines():
        line = line.strip()
        if not line:
            continue
        if not (line.startswith("¬(") and line.endswith(")")):
            raise ValueError("Unrecognized DC: " + line)
        predicates = []
        for predicate in line[2:-1].split("^"):
            match = PREDICATE.fullmatch(predicate.strip())
            if match is None:
                raise ValueError("Unrecognized predicate: " + predicate)
            left, a, operator, right, b = match.groups()
            predicates.append(
                f"{OPERATORS[operator]}(t{int(left)+1}.{a},t{int(right)+1}.{b})"
            )
        result.append("t1&t2&" + "&".join(predicates))
    return ("\n".join(result) + "\n").encode("utf-8")


def download_verified(name):
    """Return one converted golden set after checking its size and SHA-256."""
    count, expected = REFERENCES[name]
    url = SOURCE + name
    print("Downloading " + url, flush=True)
    with urlopen(url, timeout=60) as response:
        data = convert(response.read().decode("utf-8-sig"))
    if len(data.splitlines()) != count or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"{name}: converted DCs differ from the experimental reference")
    print(f"Verified {name}: {count} DCs", flush=True)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path,
                        default=Path(__file__).resolve().parent / "golden")
    args = parser.parse_args()
    outputs = {}
    for name in REFERENCES:
        outputs[f"{name}_holoclean.txt"] = download_verified(name)

    args.out.mkdir(parents=True, exist_ok=True)
    for name, data in outputs.items():
        path = args.out / name
        path.write_bytes(data)
        print(f"Saved {path}")


if __name__ == "__main__":
    main()
