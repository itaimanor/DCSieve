# Golden denial constraints

From the repository root:

```cmd
python constraints/download_golden_dcs.py
```

The script downloads the six expert-curated golden DC sets from [Martin et al.'s
artifact](https://github.com/NoSocAlgroc/DCValidity/tree/62956995ba24553cf72d9ba9a6799d6513ce9723/goldenDCs)
(*How and Why False Denial Constraints are Discovered*, PVLDB 2025).
It uses a fixed upstream revision, converts the syntax to the same HoloClean
format as the discovered DCs, and checks the SHA-256 of each output against
the experimental golden files before writing any of them.

The conversion removes type annotations, renames tuple aliases from t0/t1 to
t1/t2, and translates comparison operators. No constraints or predicates
are removed, reordered, or added. The downloaded files are ignored by Git.

COMPAS is included directly: its six DCs express the functional dependencies
in Table 1 of [Liu et al., The Cost of Representation by Subset Repairs](https://www.vldb.org/pvldb/vol18/p475-liu.pdf)
(PVLDB 2024), using the COMPAS attributes listed in the dataset documentation.

| Dataset | File | All golden DCs | DCs with at least two predicates |
|---|---|---:|---:|
| Airport | airport_holoclean.txt | 2 | 1 |
| Flight | flights_holoclean.txt | 61 | 59 |
| Food | food_holoclean.txt | 8 | 3 |
| Hospital | Hospital_holoclean.txt | 35 | 35 |
| NCVoter | ncvoter_holoclean.txt | 10 | 8 |
| Tax | tax500k_holoclean.txt | 17 | 17 |
| COMPAS | compas_holoclean.txt | 6 | 6 |

The full golden sets are retained. The ranking and filtering evaluation
considers only the golden DCs with at least two predicates.
