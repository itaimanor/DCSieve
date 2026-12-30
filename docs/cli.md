# DCSieve command-line reference

[Quick start](../README.md#quick-start) · [Inputs](#input-formats) · [Ranking](#ranking) · [Filtering](#filtering) · [Comparison semantics](#comparison-semantics) · [Outputs](#outputs)

Run the examples from the repository root after installation. Each example
uses a separate output directory. Choose a new directory on subsequent runs
or pass `--override` to replace the output files.

## Commands

| Command | Input | Operation |
| --- | --- | --- |
| `dcsieve rank` | Dataset + discovered DC file | Compute scores and rank DCs |
| `dcsieve filter` | Ranked CSV | Threshold scores and optionally remove implied DCs |
| `dcsieve run` | Dataset + discovered DC file | Run ranking followed by filtering |

Run `dcsieve rank --help`, `dcsieve filter --help` or `dcsieve run --help` to list
the available options. The tables below give the main defaults.

To run from source without installing the package, install the dependencies
with `python -m pip install -r requirements.txt` and use `python -m dcsieve`
in place of `dcsieve`. The original script entry points also work.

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

Run the ranking command above first. Keep the file name `ranked.csv` or
`ranked_detailed.csv` alongside `run_settings.json` so the filter can read
the saved column mapping and ordering modes.

```bash
dcsieve filter --ranking outputs/ranking/ranked.csv --out outputs/filtering
```

### Full pipeline with parallel workers

Use `--workers` for both stages or set the counts independently. By default
ranking uses processes and filtering uses threads. The stage-specific
settings take precedence over shared worker settings.

```bash
dcsieve run --data examples/toy.csv --constraints examples/constraints.txt --ranking-workers 4 --filtering-workers 4 --out outputs/parallel -v
```

## Input formats

### Dataset

Use a CSV file with a header and at least two rows. The default delimiter is a comma. `--delimiter` and `--encoding` can override CSV parsing. Empty fields count as missing. The string `NA` is an ordinary value.

### Denial constraints

Use UTF-8 text with one DC per line. A constraint excludes the conjunction of its predicates for two distinct tuples. The following file contains two DCs.

```text
!(t0.Group == t1.Group ^ t0.Label != t1.Label)
!(t0.Group == t1.Group ^ t0.Seq < t1.Seq)
```

The first constraint forbids two rows with the same Group but different Label. In HoloClean syntax the same DC is `t1&t2&EQ(t1.Group,t2.Group)&IQ(t1.Label,t2.Label)`.

Two tuple aliases are required. The parser accepts infix comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`, including common equality aliases), conjunctions separated by `^` or `&`, and named predicates such as `EQ(t0.Group,t1.Group)` and `IQ(t0.Label,t1.Label)`. Quoted string and numeric constants are accepted. Blank lines and lines starting with `#` or `//` are skipped.

Column names are resolved against the CSV header. Exact names take priority. The parser also recognizes unambiguous case-insensitive names and supported type suffixes. DC identifiers reflect their order in the input file. Repeated predicates inside a DC are rejected. Single-predicate DCs are recorded separately and are not scored. Ranking evaluates every ordered pair of distinct rows in the selected sample.

## Ranking

DCSieve combines partition coupling (PC), subset reduction (SR), posterior
confidence (C) and succinctness (S) using the weighted geometric mean in
Section 4.1 of the paper.

```text
Q = PC^0.3 * SR^0.3 * C^0.3 * S^0.1
```

Succinctness is `min(1, 4 / distinct_symbol_count)`, where symbols are tuple aliases, attributes, operators and constants of the original resolved DC. Zero in any positively weighted component gives a zero combined score. A deterministic, count-based posterior sampling seed allows reuse of equivalent calculations.

The `combined_score` column contains the DCSieve score. Rankings are sorted in descending DCSieve score, with source DC ID breaking ties.

### Alternative scores

Add `--all-scores` to `rank` or `run` to export these additional columns in both ranking CSVs. The rows remain ordered by `combined_score`. When another column is selected for filtering or evaluation, ties preserve the order of the input CSV. Each geometric ablation gives **equal weight to each remaining component**, including succinctness when present.

| CSV column | Components | Mean |
| --- | --- | --- |
| `no_pc` | SR, C, S | Geometric, equal weights |
| `no_sr` | PC, C, S | Geometric, equal weights |
| `no_confidence` | PC, SR, S | Geometric, equal weights |
| `no_pc_sr` | C, S | Geometric, equal weights |
| `combined_geometric_pc_sr_confidence` | PC, SR, C | Geometric, equal weights |
| `combined_arithmetic_pc_sr_confidence` | PC, SR, C | Arithmetic, equal weights |
| `combined_arithmetic_pc_sr_confidence_succinctness` | PC, SR, C, S | Arithmetic, weights 0.3, 0.3, 0.3, 0.1 |

For filtering, the last three columns also accept the aliases `geo3`, `mean3` and `mean4`, respectively. See [Score ablations](../experiments/README.md#score-ablations) for evaluating rankings against golden DCs.

```bash
dcsieve rank --data examples/toy.csv --constraints examples/constraints.txt --all-scores --out outputs/scores
dcsieve filter --ranking outputs/scores/ranked.csv --score-column combined_score geo3 no_pc no_sr no_confidence no_pc_sr mean3 mean4 --h 0 --out outputs/score_comparison
```

### Principal options

| Option | Default | Meaning |
| --- | --- | --- |
| `--histogram-backend` | `global_evidence` | Exact evidence counting method |
| `--sample-rows` | `30000` | Maximum rows to score. Smaller datasets use every row. Use `0` for all rows. |
| `--sample-type` | `random` | `random` samples uniformly without replacement. `top` takes a prefix. |
| `--seed` | `42` | Tuple sampling and posterior simulation |
| `--mc-draws` | `100000` | Posterior Monte Carlo draws |
| `--prior-alpha`, `--prior-beta` | `1`, `1` | Beta prior |
| `--alpha` | `0.05` | Posterior upper-tail probability |
| `--suppression-threshold` | `0` | Positive values permit an approximation (PC and SR replaced by suppression below the threshold) |
| `--max-predicates` | Unset | Reject the input if a DC exceeds this length |
| `--order-mode` | `auto` | Numeric or lexicographic ordering inferred per connected comparison component |
| `--workers` | `1` | Number of workers |
| `--workers-type` | `multiprocessing` for ranking | Processes or threads |

### Evidence backends

All three backends count the same ordered pairs of distinct tuples. They differ in how they construct and reuse the evidence.

- `global_evidence` (default) builds a shared sparse evidence histogram and projects it onto individual DCs. Large predicate unions or observed-pattern counts cause DCSieve to split the DCs into groups and count each group exactly. Workers reuse the prepared evidence. Each process may hold a separate copy.
- `per_dc` computes per-DC histograms with batching and bounded caching.
- `indexed_evidence` groups compatible same-column comparisons. Cases that exceed the indexed limits or require unsupported predicate shapes fall back to the exact global backend.

Use `--evidence-max-predicates`, `--evidence-max-patterns`, `--block-rows`, `--max-pair-cells` and cache options to control memory and grouping. The predicate-union grouping target does not reject a single wider DC. Changing the row sample or setting a positive suppression threshold can change scores. Switching between exact backends preserves the counts.

By default there is no user-imposed limit on DC length. The following command rejects any DC with more than nine predicates.

```bash
dcsieve rank --data examples/toy.csv --constraints examples/constraints.txt --max-predicates 9 --out outputs/limited
```

Ranking uses dense truth/support histograms with 2^k entries for a k-predicate DC, and subset/partition scoring also grows exponentially. Wide DCs can therefore exhaust memory or take a long time even without a user-imposed limit. The implementation rejects widths that cannot be represented by its packed masks or array indices.

## Filtering

See [Parameter sensitivity](../experiments/README.md#parameter-sensitivity) for examples varying the threshold and implication bound on a saved ranking.

By default, DCSieve selects a threshold using the largest drop in the positive scores, including the final drop to zero. If gaps tie, it chooses the last maximizing position. It then considers the surviving DCs in descending score order and keeps a DC unless it is implied by a group of previously retained DCs with at most `h` members.

| Option | Default | Meaning |
| --- | --- | --- |
| `--score-column` | `combined_score` | Score to filter. Select one or more exported columns. |
| `--filtering-type` | `gap` | `gap`, fixed `combined` threshold, `individual` measure thresholds, or `none` (no score filtering) |
| `--threshold` | `0.5` | Combined mode keeps positive scores at or above this value |
| `--h` | `2` | Maximum number of retained DCs in a proof. `0` disables SMT. |
| `--group-strategy` | `maximal` | Test groups of size min(h, accepted count). `all` also tests smaller sizes. |
| `--smt-timeout-ms` | `10000` | Timeout for each solver check. `0` means unlimited. |
| `--column-types` | Inferred | Override column sorts with `name:type` using `real`, `int`, `string` or `bool` |
| `--workers-type` | `threading` for filtering | Threads or processes |

### Reuse a ranking

The first command sets a manual threshold and disables implication pruning.
The second keeps only the implication stage. Both commands use the file
from [Ranking only](#ranking-only).

```bash
dcsieve filter --ranking outputs/ranking/ranked.csv --filtering-type combined --threshold 0.2 --h 0 --out outputs/threshold_only
dcsieve filter --ranking outputs/ranking/ranked.csv --filtering-type none --h 2 --out outputs/implication_only
```

The `--threshold` option applies only to `--filtering-type combined`.
A threshold of zero still excludes zero scores. Use `--filtering-type none`
to admit them. To require separate component cutoffs, use
`--filtering-type individual --individual-threshold PC:0.2,SR:0.2,confidence:0.5`.

If Z3 returns `unknown`, DCSieve keeps the DC unless another group proves it redundant. Implication witnesses, executed check counts and unknown counts are recorded in the audit results.

For standalone filtering, a ranked CSV needs a `constraint` column and the requested numeric score columns.

### Read the audit

| `filter_status` | Meaning |
| --- | --- |
| `accepted` | The DC passed all enabled checks. Check `implication_unknown` for inconclusive tests. |
| `threshold_removed` | The score filter rejected the DC. See `filter_reason` and `threshold_used`. |
| `implication_removed` | The DC follows from the retained rules listed in `implied_by_source_dc_ids`. |

The witness is a sufficient set of premises. It can include redundant premises
when the default group strategy tests only maximal groups.

## Comparison semantics

All ranking backends use the same predicate semantics. Z3 reasons about typed values, so it can interpret a comparison differently from the CSV scorer.

| Aspect | Scoring on CSV data | Logical implication (Z3) |
| --- | --- | --- |
| Equality / inequality | Exact, case-sensitive text comparison (no numeric coercion) | Equality / inequality in the inferred or supplied logical sort |
| Ordering | Numeric floating-point comparison or lexicographic text comparison | Numeric order on Int/Real or lexicographic order on String |
| Missing values | A predicate with either operand missing is false, including inequality | Missing values are outside the model. NULL constants are rejected. |
| Constants | Text for equality or lexicographic comparisons, numeric for eligible numeric ordering | Value in the selected sort |

For ranking, `--order-mode auto` (default) chooses numeric ordering per connected comparison component only when all nonmissing values of its compared columns are numeric-compatible and no string constant requires text ordering. This is inferred from the selected tuples and the entire scored DC set, before evidence is built. Otherwise the component uses lexicographic ordering. `--order-mode string` uses lexicographic order. `--order-mode numeric` requires numeric-compatible values in ordered columns. A nonnumeric literal does not qualify for numeric ordering. Equality stays textual in all three modes.

The solver checks implication over typed domains, including values that never appear in the CSV. Columns connected by comparisons share a sort. Ordering defaults to real numbers or strings according to the ordering mode. Equality-only columns default to strings, with constants and explicit `--column-types` annotations able to determine other sorts. Explicit string ordering uses string values for numeric or Boolean literals in string-typed components.

The filter reads the resolved column names and inferred ordering modes from `run_settings.json` when it is beside `ranked.csv` or `ranked_detailed.csv`. With no ranking metadata, standalone filtering defaults to numeric ordering for ordered columns unless specified otherwise. The filter records its effective column sorts.

**Example.** The strings `01` and `1` differ in the CSV and compare equal in a numeric SMT domain. Missing CSV fields are not modeled by the solver, and floating-point comparisons in ranking are not exact real arithmetic. Normalize numeric representations and use well-defined, consistent logical types for data intended for SMT pruning, or use `--h 0` when such semantics cannot be assumed. Auto ordering and the shared metadata ensure consistent ordering selection across backends and the pipeline. Empirical scoring and symbolic implication can still differ.

## Outputs

The [quick start](../README.md#quick-start) produces the following files.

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

Run-settings files record the effective configuration and available library versions. Parallel worker timings are cumulative and can exceed wall-clock time. Shared evidence construction is recorded separately from per-DC histogram access. See the timing notes in the runtime JSON files.

## Environment and tests

[requirements.txt](../requirements.txt) pins the direct experimental
dependencies. [requirements-tested.txt](../requirements-tested.txt) also
records transitive packages from a separate validation environment. The
original cluster's transitive versions were not recorded.

Run `python -m unittest discover -s tests -v` from the repository root.
The [tests](../tests/) compare histograms with direct enumeration, check
scores against a [reference ranking](../tests/fixtures/README.md), verify
filter decisions and check consistency across backends and worker modes.
The [CI workflow](../.github/workflows/tests.yml) tests Linux on Python 3.12
and 3.13.5 and Windows on Python 3.13.5. It runs the toy example without
fetching research data.
