"""Compatibility entry point for dcsieve rank."""

import sys
from dcsieve.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["rank", *sys.argv[1:]]))
