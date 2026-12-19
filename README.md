# DCSieve

[![Tests](https://github.com/itaimanor/DCSieve/actions/workflows/tests.yml/badge.svg)](https://github.com/itaimanor/DCSieve/actions/workflows/tests.yml)

DCSieve ranks and filters discovered denial constraints (DCs) for a relational dataset. It takes a CSV file and a set of already discovered two-tuple DCs, computes their quality scores, and constructs a smaller set by score thresholding and logical implication. It does not discover DCs or repair data.

## Research artifact

This repository accompanies *DCSieve: Sifting Discovered Denial Constraints*.
For a first run, use the synthetic example below. To check a published result,
start with [NCVoter at FastADC ε = 0.01](experiments/README.md). The example
covers ranking, filtering, comparison with golden DCs and plotting.

| Task | Instructions |
| --- | --- |
| Prepare benchmark data and inject noise | [Datasets](data/README.md) |
| Download discovered DCs by dataset | [Constraint archives and coverage](constraints/README.md) |
| Obtain expert reference constraints | [Golden DCs](constraints/golden/README.md) |
| Evaluate NCVoter and Hospital, compare scores and vary filtering parameters | [Experiments](experiments/README.md) |
| Measure downstream repair quality | [HoloClean and Independent](experiments/repair/README.md) |

The core CLI uses up to 30,000 rows and a 10-second timeout per implication
check by default. For larger inputs, version 0.2.0 samples rows uniformly
without replacement. Use `--sample-rows 0` to score the entire input.
The repair wrappers run in separate environments.

## Quick start

Python 3.13.5 is the version used for the Moriah experiments. Python 3.12 is also supported. The direct dependency versions in `requirements.txt` match the experimental environment.

Clone the repository, then create and activate a virtual environment:

**Windows (CMD)**

```cmd
git clone https://github.com/itaimanor/DCSieve.git
cd DCSieve
py -3.13 -m venv .venv
.venv\Scripts\activate
python -m pip install -e .
```

**Linux/macOS**

```bash
git clone https://github.com/itaimanor/DCSieve.git
cd DCSieve
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

The package depends on NumPy, pandas and Z3 (see [requirements.txt](requirements.txt)). To run straight from the source tree without installing the package, install the dependencies with `python -m pip install -r requirements.txt` and use `python -m dcsieve` instead of `dcsieve`.

Run the included synthetic example:

```bash
dcsieve run --data examples/toy.csv --constraints examples/constraints.txt --out outputs/toy
```

This ranks six multi-predicate DCs, sets aside one single-predicate DC, and retains two DCs with the default threshold and implication settings. The example is small enough to run locally.

The ranked set is in `outputs/toy/ranking/ranked.csv`; the filtered DC set is in `outputs/toy/filtering/filtered.txt`.

## Commands

| Command | Input | Operation |
| --- | --- | --- |
| `dcsieve rank` | Dataset + discovered DC file | Compute scores and rank DCs |
| `dcsieve filter` | Ranked CSV | Threshold scores and optionally remove implied DCs |
| `dcsieve run` | Dataset + discovered DC file | Run ranking followed by filtering |

Each command accepts `--help` for its complete options and defaults. The existing script entry points remain available:

```bash
python rank_only.py --help
python filter_only.py --help
python full_pipeline.py --help
```

### Ranking only

```bash
dcsieve rank --data examples/toy.csv --constraints examples/constraints.txt --out outputs/ranking
```

### Filtering a ranked set

```bash
dcsieve filter --ranking outputs/ranking/ranked.csv --out outputs/filtering
```

### Full pipeline with parallel workers

```bash
dcsieve run --data examples/toy.csv --constraints examples/constraints.txt --ranking-workers 4 --filtering-workers 4 --out outputs/parallel -v
```

## Input formats

### Dataset

Use a CSV file with a header and at least two rows. The default delimiter is a comma. `--delimiter` and `--encoding` can override CSV parsing. Empty fields are treated as missing; the string `NA` is not automatically treated as missing.

### Denial constraints

Use UTF-8 text with one DC per line. A constraint excludes the conjunction of its predicates for two distinct tuples. For example:

```text
!(t0.Group == t1.Group ^ t0.Label != t1.Label)
!(t0.Group == t1.Group ^ t0.Seq < t1.Seq)
```

The first constraint forbids two rows with the same Group but different Label. Two tuple aliases are required. The parser accepts infix comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`, including common equality aliases), conjunctions separated by `^` or `&`, and named predicates such as `EQ(t0.Group,t1.Group)` and `IQ(t0.Label,t1.Label)`. Quoted string and numeric constants are accepted. Blank lines and lines starting with `#` or `//` are skipped.

Column names are resolved against the CSV header. Exact names are preferred; nonambiguous case-insensitive names and recognized type suffixes are also supported. DC identifiers reflect their order in the input file. Repeated predicates inside a DC are rejected. Single-predicate DCs are recorded separately and are not scored. The ranking evaluates every ordered pair of distinct tuples in the selected dataset, never a sample of the pairs.

## Ranking

DCSieve combines Partition Coupling (PC), Subset Reduction (SR), posterior confidence (C), and syntactic succinctness (S):

```text
Q = PC^0.3 * SR^0.3 * C^0.3 * S^0.1
```

Succinctness is `min(1, 4 / distinct_symbol_count)`, where symbols are tuple aliases, attributes, operators and constants of the original resolved DC. Zero in any positively weighted component gives a zero combined score. A deterministic, count-based posterior sampling seed allows reuse of equivalent calculations.

The `combined_score` column contains the DCSieve score. Rankings are sorted in descending DCSieve score, with source DC ID breaking ties.

### Alternative scores

Add `--all-scores` to `rank` or `run` to export these additional columns in both ranking CSVs. The rows remain ordered by `combined_score`. Each geometric ablation gives **equal weight to each remaining component**, including succinctness when present.

| CSV column | Components | Mean |
| --- | --- | --- |
| `no_pc` | SR, C, S | Geometric, equal weights |
| `no_sr` | PC, C, S | Geometric, equal weights |
| `no_confidence` | PC, SR, S | Geometric, equal weights |
| `no_pc_sr` | C, S | Geometric, equal weights |
| `combined_geometric_pc_sr_confidence` | PC, SR, C | Geometric, equal weights |
| `combined_arithmetic_pc_sr_confidence` | PC, SR, C | Arithmetic, equal weights |
| `combined_arithmetic_pc_sr_confidence_succinctness` | PC, SR, C, S | Arithmetic, weights 0.3, 0.3, 0.3, 0.1 |

For filtering, the last three columns also accept the aliases `geo3`, `mean3` and `mean4`, respectively. See [Score ablations](experiments/README.md#score-ablations) for evaluating rankings against golden DCs.

```bash
dcsieve rank --data examples/toy.csv --constraints examples/constraints.txt --all-scores --out outputs/scores
dcsieve filter --ranking outputs/scores/ranked.csv --score-column combined_score geo3 no_pc no_sr no_confidence no_pc_sr mean3 mean4 --h 0 --out outputs/score_comparison
```

### Principal options

| Option | Default | Meaning |
| --- | --- | --- |
| `--histogram-backend` | `global_evidence` | Exact evidence counting method |
| `--sample-rows` | `30000` | Maximum rows to score. Smaller datasets use every row. Use `0` for all rows. |
| `--sample-type` | `random` | Random or top rows |
| `--seed` | `42` | Tuple sampling and posterior simulation |
| `--mc-draws` | `100000` | Posterior Monte Carlo draws |
| `--prior-alpha`, `--prior-beta` | `1`, `1` | Beta prior |
| `--alpha` | `0.05` | Posterior upper-tail probability |
| `--suppression-threshold` | `0` | Positive values permit an approximation (PC and SR replaced by suppression below the threshold) |
| `--max-predicates` | Unset | Optional maximum predicates per DC; rejects larger DCs rather than skipping them |
| `--order-mode` | `auto` | Numeric or lexicographic ordering inferred per connected comparison component |
| `--workers` | `1` | Number of workers |
| `--workers-type` | `multiprocessing` for ranking | Processes or threads |

### Evidence backends

All three backends count the same ordered, distinct tuple pairs; they differ only in how the exact evidence is constructed and reused.

- `global_evidence` (default): builds a shared sparse evidence histogram and projects it onto individual DCs. Large predicate unions or observed-pattern counts trigger exact grouping/splitting rather than truncated counts. Workers reuse the prepared evidence; process-based workers may hold copies in their own memory.
- `per_dc`: computes per-DC histograms with batching and bounded caching.
- `indexed_evidence`: groups compatible same-column comparisons. Cases that exceed the indexed limits or require unsupported predicate shapes fall back to the exact global backend.

Use `--evidence-max-predicates`, `--evidence-max-patterns`, `--block-rows`, `--max-pair-cells` and cache options to control memory and grouping. The predicate-union grouping target does not reject a single wider DC. `--sample-rows` and a positive `--suppression-threshold` are separate, optional approximations; switching the histogram backend is not.

There is no default user-imposed DC-length limit. To require at most nine predicates per DC, for example:

```bash
dcsieve rank --data examples/toy.csv --constraints examples/constraints.txt --max-predicates 9 --out outputs/limited
```

Ranking uses dense truth/support histograms with 2^k entries for a k-predicate DC, and subset/partition scoring also grows exponentially. Wide DCs can therefore exhaust memory or take a long time even without a user-imposed limit. The implementation rejects widths that cannot be represented by its packed masks or array indices.

## Filtering

See [Parameter sensitivity](experiments/README.md#parameter-sensitivity) for examples varying the threshold and implication bound on a saved ranking.

By default, DCSieve selects a threshold using the largest drop in the positive scores, including the final drop to zero. If gaps tie, it chooses the last maximizing position. It then considers the surviving DCs in descending score order and keeps a DC unless it is implied by a group of previously retained DCs with at most `h` members.

| Option | Default | Meaning |
| --- | --- | --- |
| `--score-column` | `combined_score` | Score to filter; alternative score aliases include `geo3`, `mean3`, `mean4` when exported |
| `--filtering-type` | `gap` | `gap`, fixed `combined` threshold, `individual` measure thresholds, or `none` (no score filtering) |
| `--threshold` | `0.5` | Combined mode keeps positive scores at or above this value |
| `--h` | `2` | Bound on implication premise size; use `0` to disable SMT |
| `--group-strategy` | `maximal` | Test groups of size min(h, accepted count); `all` also tests smaller sizes |
| `--smt-timeout-ms` | `10000` | Timeout for each solver check; `0` means unlimited |
| `--column-types` | Inferred | Override column sorts: `real`, `int`, `string`, `bool` |
| `--workers-type` | `threading` for filtering | Threads or processes |

For example, to select a manual threshold and disable implication pruning:

```bash
dcsieve filter --ranking outputs/ranking/ranked.csv --filtering-type combined --threshold 0.2 --h 0 --out outputs/threshold_only
```

A solver result of unknown is not evidence of implication: the DC is kept if no other premise group proves it redundant. Implication witnesses, executed check counts and unknown counts are recorded in the audit results.

For standalone filtering, a ranked CSV needs a `constraint` column and the requested numeric score columns.

## Comparison semantics

Every ranking backend uses the same predicate semantics.

| Aspect | Scoring on CSV data | Logical implication (Z3) |
| --- | --- | --- |
| Equality / inequality | Exact, case-sensitive text comparison (no numeric coercion) | Equality / inequality in the inferred or supplied logical sort |
| Ordering | Numeric floating-point comparison or lexicographic text comparison | Numeric order on Int/Real or lexicographic order on String |
| Missing values | A predicate with either operand missing is false, including inequality | No missing-value model; NULL constants are rejected |
| Constants | Text form for equality or lexicographic comparisons; numeric value for eligible numeric ordering | Value in the selected sort |

For ranking, `--order-mode auto` (default) chooses numeric ordering per connected comparison component only when all nonmissing values of its compared columns are numeric-compatible and no string constant requires text ordering. This is inferred from the selected tuples and the entire scored DC set, before evidence is built. Otherwise the component uses lexicographic ordering. `--order-mode string` uses lexicographic order. `--order-mode numeric` requires numeric-compatible values in ordered columns; a nonnumeric literal does not qualify for numeric ordering. Equality stays textual in all three modes.

For implication, the solver operates over typed domains, not over the observed CSV or a finite set of values. Columns connected by comparisons share a sort. Ordering defaults to real numbers or strings according to the ordering mode; equality-only columns default to strings, with constants and explicit `--column-types` annotations able to determine other sorts. Explicit string ordering uses string values for numeric or Boolean literals in string-typed components.

Keep a DCSieve-generated ranking next to its `run_settings.json`: the metadata contains the resolved column names and inferred ordering modes, so the filter can reuse them. With no ranking metadata, standalone filtering defaults to numeric ordering for ordered columns unless specified otherwise. The filter records its effective column sorts.

**Important:** CSV text equality and typed SMT equality are not universally interchangeable. For instance, `01` and `1` are different text values but equal in a numeric SMT domain. Missing CSV fields are not modeled by the solver, and floating-point comparisons in ranking are not exact real arithmetic. Normalize numeric representations and use well-defined, consistent logical types for data intended for SMT pruning, or use `--h 0` when such semantics cannot be assumed. Auto ordering and the shared metadata ensure consistent ordering selection across backends and the pipeline; they do not eliminate these differences between empirical scoring and symbolic implication.

## Outputs

Each run creates its own output directory. Existing files are not overwritten unless `--override` is supplied. For the full pipeline:

```text
outputs/toy/
├── ranking/
│   ├── ranked.csv
│   ├── ranked_detailed.csv
│   ├── single_predicate.csv
│   ├── run_settings.json
│   ├── runtime.csv
│   └── runtime.json
├── filtering/
│   ├── filtered.csv
│   ├── filtered.txt
│   ├── removed.csv
│   ├── removed.txt
│   ├── audit.csv
│   ├── run_settings.json
│   ├── runtime.csv
│   └── runtime.json
├── runtime.csv
└── runtime.json
```

Detailed ranking outputs include suppression, all component scores, violation counts, ordered pair counts, cache status and per-DC timings. Filter audit rows include the decision, threshold, source IDs of implication witnesses, and SMT timing and status information. Multiple filtering scores produce a set of CSV and TXT files for each selected score.

Run-settings files record the effective configuration and available library versions. Parallel worker timings are cumulative and can exceed wall-clock time; shared evidence construction is recorded separately from per-DC histogram access. See the timing notes in the runtime JSON files.

## Citation

If you use DCSieve, please cite *DCSieve: Sifting Discovered Denial Constraints*
by Itai Manor, Nadav Navon, Felix Naumann, Benny Kimelfeld and Amir Gilad.
See [CITATION.cff](CITATION.cff) for the software citation.

## Tests

Correctness and regression tests are in [tests/](tests/), separate from the implementation. No additional test dependency is needed.

```bash
python -m unittest discover -s tests -v
```

Tests compare exact histograms with independent tuple-pair enumeration, check the combined score and threshold logic, exercise real SMT implication and conservative unknown handling, compare ranking scores with a fixed reference from the existing Q4 implementation, and check consistency across backends and worker configurations. They also verify the CLI and the ranking/filtering column-type handoff.

The exact direct dependency versions in [requirements.txt](requirements.txt) match the Moriah experimental environment. [requirements-tested.txt](requirements-tested.txt) records the transitive dependencies of the local validation environment as well; the historical Moriah transitive versions were not collected.

### Continuous integration

GitHub Actions runs the same tests automatically on pushes and pull requests.
The [test workflow](.github/workflows/tests.yml) installs DCSieve in clean
Linux (Python 3.13.5 and 3.12) and Windows (Python 3.13.5) environments, runs
the correctness and regression suite, and executes the installed command on
the synthetic example. It can also be triggered manually from the
[Actions tab](https://github.com/itaimanor/DCSieve/actions/workflows/tests.yml).

The workflow does not execute the full experimental evaluation, download
research datasets, or require access to the cluster.
