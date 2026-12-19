# Benchmark datasets

Datasets are downloaded from their original research artifacts. No dataset
CSV files are distributed with DCSieve.

## Download

From the DCSieve repository root, using Python 3.12 or 3.13:

```cmd
python data/download_datasets.py
```

This downloads all benchmark datasets except COMPAS (see below). To download
only selected datasets:

```cmd
python data/download_datasets.py --datasets flight hospital
```

Files are saved under `data/datasets/<dataset>/`. No additional Python
packages are required. The script checks table dimensions and does not
overwrite existing files.

### Martin et al. (DCValidity)

Source: [How and Why False Denial Constraints are Discovered](https://www.vldb.org/pvldb/vol18/p3477-martin.pdf)
(Martin et al., PVLDB 2025).
[Dataset repository](https://github.com/NoSocAlgroc/DCValidity/tree/master/datasets).

| Dataset | Full CSV | Rows | Attributes |
|---|---|---:|---:|
| Airport | airport.csv | 55,113 | 11 |
| Flight | flights.csv | 499,308 | 20 |
| Food | food.csv | 200,000 | 16 |
| Hospital | Hospital.csv | 114,919 | 15 |
| NCVoter | ncvoter.csv | 675,000 | 15 |
| Tax | tax500k.csv | 499,999 | 15 |

The downloader also creates a `*_top_15000.csv` file for each dataset,
containing its first 15,000 data rows in the original order, as used for
golden-DC evaluation. The complete tables are retained for larger-scale
experiments.

NCVoter's upstream CSV contains malformed UTF-8 bytes. To follow the
experimental data preparation, the downloader normalizes it to UTF-8,
replacing invalid byte sequences with the Unicode replacement character
(U+FFFD). It checks the SHA-256 of both normalized files against the
experimental references and warns if either differs.

### UniClean repair benchmarks

Source: [UniClean benchmark](https://github.com/qzkinhit/UniClean-bench-Result)
(Ding et al., PVLDB 2025).

| Dataset | Rows | Attributes | Clean file | Dirty file |
|---|---:|---:|---|---|
| Flight-short | 2,376 | 7 | clean_index.csv | dirty_index.csv |
| Hospital-1k | 1,000 | 19 | hospital_clean.csv | dirty.csv |

Both clean and dirty versions are obtained from UniClean's indexed CSVs.
The Flight-short index column is retained; the Hospital-1k index column is
removed. Hospital-1k retains the column ordering of the experimental files,
so compare columns by name. UniClean's original missing-value marker
(`empty`) is retained.

### COMPAS (manual download)

Download [compas-scores-raw.csv from ProPublica](https://github.com/propublica/compas-analysis/blob/master/compas-scores-raw.csv)
using the **Download raw file** button. See also
[ProPublica's methodology](https://www.propublica.org/article/how-we-analyzed-the-compas-recidivism-algorithm).

Use the following ten attributes, in this order:

```text
DecileScore
ScoreText
Scale_ID
DisplayText
RecSupervisionLevel
RecSupervisionLevelText
FirstName
LastName
DateOfBirth
Sex_Code_Text
```

The preprocessed COMPAS dataset used in DCSieve contains 60,798 rows;
ranking, filtering, and repair use a 30,000-row instance. Larger samples
are used in the scalability and sample-stability experiments.

The six golden DCs are based on the FDs in Table 1 of Liu et al.,
[The Cost of Representation by Subset Repairs](https://www.vldb.org/pvldb/vol18/p475-liu.pdf)
(PVLDB 2024), whose [artifact](https://github.com/louisja1/RS-repair)
also uses the same ten attributes.

Keep the selected COMPAS files locally in `data/datasets/compas/`.
Exact reconstruction of the preprocessed rows or experimental sample is
not automated here.

## Generate noise

The original R-noise generator is provided in `rnoise_inject.py`. For example:

```cmd
python data/rnoise_inject.py --data data/datasets/flight/flights_top_15000.csv --noise-level 0.5 1 5 --seed 7 31 42 --out data/noisy/flight
```

For the extended noise levels, use `--noise-level 3 7 10 20` with the
appropriate input file. The generator creates one file per level and seed.
Defaults are equal probabilities of typo and active-domain replacement,
uniform replacement values, and nonmissing cell selection with replacement.
The requested noise percentage controls the number of injection attempts;
the fraction of distinct changed cells can be lower.

Use `python data/rnoise_inject.py --help` for all options.

Keep downloaded and generated datasets local; they are ignored by Git.
