# DCSieve

[![Tests](https://github.com/itaimanor/DCSieve/actions/workflows/tests.yml/badge.svg)](https://github.com/itaimanor/DCSieve/actions/workflows/tests.yml)
[Full paper](full_version.pdf) · [CLI reference](docs/cli.md) · [Experiments](experiments/README.md) · [Software release](https://github.com/itaimanor/DCSieve/releases/tag/v0.2.0)

DCSieve ranks and filters discovered denial constraints (DCs). Given a CSV
file and a set of two-tuple DCs, it scores each rule by how strongly its
predicates depend on one another, how reliably the rule holds and how
simply it can be stated. It then removes low-scoring DCs and
those implied by a few higher-ranked ones, recording why each was removed.

On clean **NCVoter**, DCSieve reduces 512 candidates to seven rules while
keeping all six expert-curated rules found by the discovery algorithm.
[Reproduce this result](#reproduce-a-paper-result) or start with the small example below.

## Quick start

Use Python 3.12 or 3.13. The experiments used 3.13.5. The example uses
[files included in the repository](examples/).

```sh
git clone https://github.com/itaimanor/DCSieve.git
cd DCSieve
```

**Linux or macOS**

```sh
python3.13 -m venv .venv
source .venv/bin/activate
```

**Windows (CMD)**

```cmd
py -3.13 -m venv .venv
.venv\Scripts\activate.bat
```

For Python 3.12, replace `3.13` with `3.12`. The remaining commands work on either platform.

```sh
python -m pip install -e .
dcsieve run --data examples/toy.csv --constraints examples/constraints.txt --out outputs/toy
```

### Check the result

Of the seven input DCs, DCSieve sets aside one single-predicate DC, ranks
six and keeps two. Open `outputs/toy/filtering/filtered.txt` to see them.

```text
!(t0.Group == t1.Group ^ t0.Label != t1.Label)
!(t0.Label == t1.Label ^ t0.Group != t1.Group)
```

The first rule says that rows in the same group must have the same label.
The second says that rows with the same label must belong to the same group.

| File under `outputs/toy/` | What to look for |
| --- | --- |
| `ranking/ranked.csv` | DCs 1 and 2 tie for first with `combined_score` ≈ 0.9536. |
| `ranking/single_predicate.csv` | DC 7 is listed separately. |
| `filtering/audit.csv` | DCs 3–6 all score zero, so the score filter removes them. |

### See why a rule is redundant

DC 3 requires rows with the same group **and code** to agree on the label.
DC 1 already requires this for every pair in the same group. To see this
implication in the audit, reuse the ranking and switch off score filtering.

```sh
dcsieve filter --ranking outputs/toy/ranking/ranked.csv --filtering-type none --h 1 --out outputs/logic
```

In `outputs/logic/audit.csv`, DC 3 now has status `implication_removed` and
`implied_by_source_dc_ids` is `1`. This time five DCs survive.

## Run on your own data

Replace the two input paths in `dcsieve run` and choose a fresh output
directory. Use a CSV with a header and a UTF-8 file with one DC per line.
You can supply rules in the [example syntax](examples/constraints.txt) or
HoloClean format from any discovery algorithm.

- **Rank once.** `dcsieve rank` scores each DC using all ordered pairs of
  distinct rows in a uniform sample of up to 30,000 rows. Use
  `--sample-rows 0` for all rows.
- **Reuse the ranking.** `dcsieve filter` uses the largest score gap by default,
  then checks implication with Z3 using up to two retained DCs. Each check
  has a 10-second timeout. Use `--h 0` to skip implication.
- **Keep the metadata.** Leave `ranked.csv` beside `run_settings.json` when
  reusing a ranking. Check [comparison semantics](docs/cli.md#comparison-semantics)
  if your data contain missing values or mixed numeric formats.

See the [CLI reference](docs/cli.md) for input syntax, scoring, parallel
workers, thresholds and output files. Run `dcsieve run --help` to list options.

## Reproduce a paper result

Run this command from the repository root after installation.

```sh
python -m experiments.reproduce_ncvoter
```

This downloads and verifies the inputs for clean NCVoter (FastADC ε = 0.01),
uses the first 15,000 rows and checks the ranking and filtering results
against Section 5.2. Allow about 100 MB of downloads and a few minutes.

The check prints `PASS` if it reproduces the result. FastADC found six of
the eight eligible golden DCs. All six occupy ranks 1–6 and survive
filtering. Average precision is 1, filtered precision is 6/7 and recall
among the discovered goldens is 1.
See `outputs/ncvoter_check/evaluation/metrics.json` for the measurements.
To repeat the check, add `--out outputs/ncvoter_repeat` or use another new directory.

| Paper section | What you can run or inspect |
| --- | --- |
| §5.1 · Inputs | [Datasets and noise](data/README.md), [discovered DCs](constraints/README.md) and [golden DCs](constraints/golden/README.md) |
| §5.2 · Ranking and filtering | [NCVoter](experiments/README.md#ncvoter) and [Hospital](experiments/README.md#hospital) step by step |
| §5.3 · Data repair | [HoloClean and MuSe-Independent](experiments/repair/README.md) in separate environments |
| §5.4 · Runtime and sampling | [Constraint sets and sampling instructions](constraints/README.md#runtime-and-sampling) |
| §5.5 · Design choices | [Score ablations](experiments/README.md#score-ablations) and [filter settings](experiments/README.md#parameter-sensitivity) |

The [experiment guide](experiments/README.md#scope) explains which results
the code reproduces and where the linked paper differs.

## Tests

Run the [test suite](tests/) locally without downloading benchmark data.

```sh
python -m unittest discover -s tests -v
```

## Citation

Itai Manor, Nadav Navon, Felix Naumann, Benny Kimelfeld and Amir Gilad.
[*DCSieve: Assessing and Sifting Discovered Denial Constraints*](full_version.pdf).
See [CITATION.cff](CITATION.cff) for the software citation.
