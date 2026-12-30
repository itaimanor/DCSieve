# Experimental evaluation

[NCVoter](#ncvoter) · [Hospital](#hospital) · [Atomicity](#atomicity-baseline) · [Ablations](#score-ablations) · [Filter settings](#parameter-sensitivity) · [Repair](repair/README.md)

Run the commands from the repository root after [installation](../README.md#quick-start).
The examples evaluate rankings and filtered sets against expert-curated
reference constraints, which the paper calls *golden DCs*.

## Verify one result

```sh
python -m experiments.reproduce_ncvoter
```

This checks the clean NCVoter result at FastADC ε = 0.01 (Figures 3 and 5).
It downloads or verifies the prepared CSVs under `data/datasets/ncvoter/`,
checks the golden file and the release archive, and runs the same pipeline
as [Example 1](#ncvoter). The check requires internet access. The first run
downloads about 100 MB. Allow a few minutes with four ranking workers.

A successful check prints `PASS`. A checksum or result mismatch exits with a
nonzero status. Inspect `outputs/ncvoter_check/evaluation/metrics.json` for
the metrics and `golden_matches.csv` in the same directory for the individual
rules. The two input DC files are in `outputs/ncvoter_check/inputs/`.
For a second run, choose a new directory with `--out`. The manual steps
below use separate paths and also support plotting.

## Scope

- The examples reproduce individual configurations. The plots show these
  runs separately. They do not aggregate all configurations in the paper.
- The [archives](../constraints/README.md) supply discovery output. FastADC,
  Hydra and the adapted [Atomicity test](#atomicity-baseline) are external.
- [HoloClean and MuSe-Independent](repair/README.md) run in separate
  environments. The wrappers evaluate a supplied set of DCs. They do not
  generate the size-matched control sets in Section 5.3.
- [Runtime and sampling](../constraints/README.md#runtime-and-sampling)
  describes the additional inputs and sample construction for Section 5.4.

The December 25, 2026 [full paper](../full_version.pdf) predates corrections
to the ranking counts and repair comparison. In Figure 3 of that version,
518 is the number of discovered NCVoter DCs. Six have a single predicate,
leaving 512 ranked candidates.

## Experimental settings

The defaults in version 0.2.0 follow Section 5.1. Prepare the input instance
before ranking. For the six Martin benchmarks use the first 15,000 rows
produced by the [downloader](../data/README.md). For COMPAS use the prepared
30,000-row instance. Sampling the raw file does not reconstruct that instance.

| Setting | Default |
| --- | --- |
| Rows | All rows up to 30,000, otherwise a uniform sample without replacement |
| Sampling and posterior seed | 42 |
| Posterior | Beta(1,1), 100,000 draws, α = 0.05 |
| Score | Weighted geometric mean of SR, PC, confidence and succinctness (0.3, 0.3, 0.3, 0.1) |
| Filtering | Largest positive-score gap, implication bound 2 |
| Solver timeout | 10,000 ms per check |

The examples explicitly use `--sample-rows 0` on the prepared 15,000-row
files. This produces the same rows as the default cap. Noise seeds 7, 31 and
42 control the input corruption separately. Use the matching discovered DCs
for each noisy input and consult the [release coverage](../constraints/README.md).

## Optional plots

The metric commands work with the base installation. To generate figures,
install Matplotlib once and add `--plot` to either evaluation command in step 4.

```sh
python -m pip install -r experiments/requirements.txt
```

## NCVoter

**Example 1 · Clean data, FastADC ε = 0.01.** Six of the eight eligible
golden DCs were discovered. DCSieve ranks them first through sixth and
retains them all in a set of seven DCs.

### 1. Prepare inputs

```cmd
python data/download_datasets.py --datasets ncvoter
python constraints/download_golden_dcs.py
```

Download [constraints_ncvoter.zip](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_ncvoter.zip).
Extract it into `constraints/`, preserving its existing folder structure.
If the archive is already extracted elsewhere, substitute that local path.
The commands use these three files.

- `data/datasets/ncvoter/ncvoter_top_15000.csv`
- `constraints/ncvoter/clean/fastadc_10-2.txt`
- `constraints/golden/ncvoter_holoclean.txt`

### 2. Rank

```cmd
dcsieve rank --data data/datasets/ncvoter/ncvoter_top_15000.csv --constraints constraints/ncvoter/clean/fastadc_10-2.txt --sample-rows 0 --seed 42 --mc-draws 100000 --alpha 0.05 --prior-alpha 1 --prior-beta 1 --workers 4 --out outputs/ncvoter_10-2/ranking -v
```

DCSieve sets aside six of the 518 DCs because each has only one predicate.
It scores the remaining 512 on all 15,000 rows.

### 3. Filter

```cmd
dcsieve filter --ranking outputs/ncvoter_10-2/ranking/ranked.csv --filtering-type gap --h 2 --smt-timeout-ms 10000 --out outputs/ncvoter_10-2/filtering -v
```

### 4. Evaluate

```cmd
python -m experiments.evaluate_goldens --constraints constraints/ncvoter/clean/fastadc_10-2.txt --goldens constraints/golden/ncvoter_holoclean.txt --ranking outputs/ncvoter_10-2/ranking/ranked.csv --audit outputs/ncvoter_10-2/filtering/audit.csv --out outputs/ncvoter_10-2/evaluation
```

### Reproduced measurements

The NCVoter check reproduced these measurements on Linux with DCSieve 0.2.0
and Python 3.13.5.

| Measure | Reproduced value |
| --- | ---: |
| Discovered DCs (including single-predicate DCs) | 518 |
| Ranked candidates | 512 |
| Discovered goldens / eligible goldens | 6 / 8 |
| Precision@5 | 1.000 |
| Precision@10 | 0.600 |
| Precision@6 | 1.000 |
| Average precision | 1.000 |
| nDCG@8 | 1.000 |
| nDCG@10 | 1.000 |
| Last golden rank | 6 |
| Gap threshold | 0.9593 |
| DCs passing threshold | 7 |
| DCs removed by implication | 0 |
| Filtered DCs | 7 |
| Direct / implication-removed goldens | 6 / 0 |
| Goldens removed by threshold | 0 |
| Reduction | 98.63% |
| Input precision | 0.012 |
| Filtered precision | 0.857 |
| Recall | 1.000 |
| Implied recall | 1.000 |
| Unknown SMT results | 0 |

Recall uses the six discovered goldens as its denominator. Atomicity retained
14 DCs, including all six discovered goldens (precision 0.429).

## Hospital

**Example 2 · Clean data, exact FastADC.**

The last of the 35 golden DCs appears at rank 145. Filtering retains 22
directly and removes 13 by implication, giving implied recall of 1.

### 1. Prepare inputs

```cmd
python data/download_datasets.py --datasets hospital
python constraints/download_golden_dcs.py
```

Download [constraints_hospital.zip](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_hospital.zip).
Extract the ZIP into `constraints/`, preserving its existing folder structure.
If the archive is already extracted elsewhere, substitute that local path in the
commands. The three inputs are listed below.

- `data/datasets/hospital/Hospital_top_15000.csv`
- `constraints/hospital/clean/fastadc_0.txt`
- `constraints/golden/Hospital_holoclean.txt`

### 2. Rank

```cmd
dcsieve rank --data data/datasets/hospital/Hospital_top_15000.csv --constraints constraints/hospital/clean/fastadc_0.txt --sample-rows 0 --seed 42 --mc-draws 100000 --alpha 0.05 --prior-alpha 1 --prior-beta 1 --workers 4 --out outputs/hospital_exact/ranking -v
```

Here all 15,000 tuples are used (the dataset is smaller than the paper's
30,000-tuple scoring limit). The ranking has 462 multi-predicate DCs. The scoring
parameters are specified explicitly. The exact global evidence backend is the
default. Change the number of workers to suit your machine.

### 3. Filter

```cmd
dcsieve filter --ranking outputs/hospital_exact/ranking/ranked.csv --filtering-type gap --h 2 --smt-timeout-ms 10000 --out outputs/hospital_exact/filtering -v
```

This uses the automatic gap threshold and implication groups of size at most
two. The per-check timeout is 10 seconds, as in the paper. A solver result of
unknown does not justify removing a DC.

### 4. Evaluate

```cmd
python -m experiments.evaluate_goldens --constraints constraints/hospital/clean/fastadc_0.txt --goldens constraints/golden/Hospital_holoclean.txt --ranking outputs/hospital_exact/ranking/ranked.csv --audit outputs/hospital_exact/filtering/audit.csv --out outputs/hospital_exact/evaluation
```

Omit `--audit` to evaluate ranking alone. Add `--plot` for [optional plots](#optional-plots).

The script writes `metrics.json`, `golden_matches.csv`, and (with `--plot`)
`ranking_quality.png/pdf` and `filtering_quality.png/pdf` in the specified
output directory. These figures show the cumulative retrieval of discovered
goldens and the effect of filtering on set size and golden recovery. They are
example-level figures, not automatic reconstructions of the paper's aggregate
plots.

### Reproduced measurements

The original Windows validation used DCSieve 0.1.2 and Python 3.13.5
with the experimental CSVs, 100,000 posterior draws and seed 42. Both
examples matched the original ranking order and filtering results.

| Measure | Reproduced value |
| --- | ---: |
| Input DCs | 462 |
| Discovered goldens / eligible goldens | 35 / 35 |
| Precision@5 | 0.800 |
| Precision@10 | 0.600 |
| Precision@35 | 0.657 |
| Average precision | 0.692 |
| nDCG@10 | 0.691 |
| nDCG@35 | 0.697 |
| Last golden rank | 145 |
| Gap threshold | 0.1250 |
| DCs passing threshold | 248 |
| DCs removed by implication | 125 |
| Filtered DCs | 123 |
| Direct / implication-removed goldens | 22 / 13 |
| Goldens removed by threshold | 0 |
| Reduction | 73.38% |
| Input precision | 0.076 |
| Filtered precision | 0.179 |
| Recall | 0.629 |
| Implied recall | 1.000 |
| Unknown SMT results | 1 |

The threshold stage retains all 35 discovered goldens before implication.
The reproduced run recorded one unknown SMT result while testing a
non-golden DC that was ultimately retained. This did not affect golden
recovery. Solver unknown counts and runtime may vary across environments.

On the Windows validation machine, the NCVoter example took approximately
one minute and the Hospital example approximately 31 minutes for ranking
and filtering combined (four ranking workers, one filtering worker).
These are indicative durations, not runtime benchmarks.

Running the filter with `--h 0` instead of `--h 2` is a useful
threshold-only comparison: 248 DCs, precision 35/248, recall 1.0. Use a separate
output folder for that run and pass its own audit to the evaluator.

## Atomicity baseline

We adapted the Atomicity test from Martin et al.,
[How and Why False Denial Constraints are Discovered](https://www.vldb.org/pvldb/vol18/p3477-martin.pdf)
(PVLDB 2025). See “Discover all atomic sets of predicates” in the
[DCValidity notebook](https://github.com/NoSocAlgroc/DCValidity/blob/master/results.ipynb).

We applied the test directly to the discovered DCs, including those beyond
the notebook’s enumeration depth. We retained the original statistical
criterion and its two-standard-deviation threshold.

The DCValidity notebook automatically retains single-predicate DCs.
For the comparison against golden DCs, we set these aside before evaluating
either Atomicity or DCSieve. For example, the NCVoter run above had 518
discovered DCs, of which 512 had at least two predicates. Atomicity retained
14 of those 512, including all six discovered multi-predicate goldens
(precision 6/14, recall 6/6).

The commands above run DCSieve only. This repository does not include the
adapted Atomicity implementation.

## Score ablations

After preparing the inputs in Example 1, rank NCVoter once with all scores enabled.
The second command computes ranking metrics, including average precision (AP),
with PC omitted.

```cmd
dcsieve rank --data data/datasets/ncvoter/ncvoter_top_15000.csv --constraints constraints/ncvoter/clean/fastadc_10-2.txt --sample-rows 0 --seed 42 --mc-draws 100000 --alpha 0.05 --prior-alpha 1 --prior-beta 1 --workers 4 --all-scores --out outputs/ncvoter_10-2/ranking_all -v
python -m experiments.evaluate_goldens --constraints constraints/ncvoter/clean/fastadc_10-2.txt --goldens constraints/golden/ncvoter_holoclean.txt --ranking outputs/ncvoter_10-2/ranking_all/ranked.csv --score-column no_pc --out outputs/ncvoter_10-2/eval_no_pc
```

Repeat only the evaluation command, changing both `--score-column` and `--out`.
Use the literal CSV column names from the [score table](../docs/cli.md#alternative-scores).

- Use `combined_score` for the baseline.
- Use `no_pc`, `no_sr`, `no_confidence`, or `no_pc_sr` to omit the indicated components.
- Use `combined_geometric_pc_sr_confidence` to omit succinctness. All five ablations weight the remaining components equally.
- Use `combined_arithmetic_pc_sr_confidence_succinctness` to change the mean while keeping the baseline weights.

AP requires only the ranking. For filtering metrics, filter on the same score
and pass the resulting `audit.csv` to the evaluator with `--audit`.

The full comparison covers 61 FastADC configurations with at least one
discovered golden DC (21 clean and 40 noisy). The 43-configuration subset
requires at least half of the golden DCs to be discovered. For noisy data,
compute AP separately for each seed and average over the same available seeds
for every score within the configuration.

## Parameter sensitivity

Reuse the saved ranking from Example 2. Write each setting to a distinct directory.
The first command fixes the threshold at 0.30 and the second isolates the automatic
gap threshold by disabling implication pruning.

```cmd
dcsieve filter --ranking outputs/hospital_exact/ranking/ranked.csv --filtering-type combined --threshold 0.30 --h 2 --smt-timeout-ms 10000 --out outputs/hospital_exact/tau_030
dcsieve filter --ranking outputs/hospital_exact/ranking/ranked.csv --filtering-type gap --h 0 --smt-timeout-ms 10000 --out outputs/hospital_exact/gap_h0
```

- **Threshold.** Vary `--threshold` from 0 to 1 in steps of 0.05 with `--h 2`. Combined mode keeps positive scores greater than or equal to the threshold. At zero it still excludes zero scores. Use `--filtering-type gap --h 2` for the automatic comparison or `--filtering-type none --h 2` for implication pruning alone.
- **Implication bound.** Keep `--filtering-type gap` fixed. The study considered bounds from 0 through 9. The default is 2. Start with 0 and 2 on Hospital. Use a small input for larger bounds.

### Implication search and practical limits

For a candidate preceded by `m` accepted DCs, the default `--group-strategy maximal`
tests groups of size `min(h, m)` until a witness is found or the groups are
exhausted. Any implying group remains sufficient when extended with more
premises. The alternative `--group-strategy all` starts with singletons and
works up to the bound. At `h = 0` both skip implication.

With 100 accepted DCs and `h = 9`, the default search can require over
1.9 trillion checks for a single candidate. The timeout applies to each
solver call. A candidate is retained if no check establishes implication,
including when some checks return unknown.

Appendix A.4.5 used core-based or hitting-set-based searches for bounds
other than 0 and 2. The released CLI enumerates combinations. Runtime and
the first witness found can differ. The appendix also reports a stricter
recall measure that credits an implication removal only if every recorded
premise is golden. The evaluator reports ordinary implied recall. To compute
the stricter measure, count retained discovered goldens plus removed goldens
whose nonempty `implied_by_source_dc_ids` are all discovered golden IDs,
then divide by the number of discovered goldens when positive. Use
`golden_matches.csv` and the corresponding `audit.csv`.

### Comparing settings

Repeat Example 2, step 4, with each run's `audit.csv` and a separate evaluation
directory. Compare output size, precision, recall and implied recall. For the
bound comparison, average sizes over seeds within each configuration, then
over configurations. Compute the relative reduction as
`1 - mean_size(h) / mean_size(0)`. The evaluator's own reduction uses the
original candidate set as its denominator.

## Evaluate other configurations

Substitute the dataset, discovered DC file and corresponding golden file.
For noisy data, use the noise-generation code in `data/` and the matching
noise-level and seed directory from the constraints release. Keep the two
versions aligned. The experiment evaluates the complete multi-predicate
candidate set, not only the positive-score DCs.

The matching procedure uses the DCSieve parser and DC canonicalization.
Predicate order, tuple alias renaming, global tuple exchange, and equivalent
operand reversal do not affect identity. Attribute capitalization is ignored
to accommodate the historical golden files (e.g. Tax's FName/Fname). Conflicting
case-only column names in the discovered set are rejected. No arbitrary SMT
equivalence or implication is used to label a DC golden. The original golden
IDs and the matching candidate IDs are recorded separately.

- `G`: supplied golden DCs with at least two predicates.
- `G_f`: those present in the discovered multi-predicate DC set.
- AP: average precision at the ranks of the `G_f` discovered goldens.
- P@k, R@k, nDCG@k: at cutoffs 5, 10, G and G_f (positive, distinct cutoffs).
- Filtering recall: retained goldens divided by G_f.
- Implied recall: retained goldens plus those removed by successful implication
  checks recorded in the audit, divided by G_f. The evaluator verifies that
  recorded premise IDs were retained and preceded the removed DC. It does not
  rerun the solver or compute a full logical closure.

Undefined quantities are JSON `null` (e.g. recall when G_f = 0, precision for an
empty output, or ranking metrics when k exceeds the candidate count).
The evaluator checks that the ranking and audit contain the complete candidate
set with the original source IDs. Cases where one golden matches multiple
candidate rows are rejected rather than counted twice.

Alternative score columns present in a ranked CSV can be selected with
`--score-column NAME`. The evaluator orders by that score descending, preserving
the input CSV order for ties, as the filter does. When evaluating filtering,
supply the audit from filtering on that same score column. No ranking
recomputation is required merely to evaluate an existing score.
