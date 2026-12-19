# Discovered Denial Constraints

The discovered denial constraint (DC) sets used in the experimental evaluation are distributed as dataset-specific ZIP archives.

## Download

The archives are available in the [Discovered Denial Constraint Sets release](https://github.com/itaimanor/DCSieve/releases/tag/constraints-v1.0).

Download and extract the archive corresponding to the desired dataset into this directory.

## Organization

Constraint sets are organized by dataset, data condition, noise level, random seed, discovery algorithm, and approximation parameter.

- `clean/`: DCs discovered on clean data.
- `noisy/noise_<level>/seed_<seed>/`: DCs discovered on data with injected noise.
- `dirty/`: DCs discovered on existing dirty repair benchmarks.

## Naming conventions

| Filename | Discovery method |
|---|---|
| `fastadc_0.txt` | FastADC, exact discovery |
| `fastadc_10-1.txt` | FastADC, approximation 0.1 |
| `fastadc_10-2.txt` | FastADC, approximation 0.01 |
| `fastadc_10-3.txt` | FastADC, approximation 0.001 |
| `hydra.txt` | Hydra |

Noise levels are expressed as percentages. The included random seeds are 7, 31, and 42.

## Archive coverage

Each archive contains the dataset folder. For example, extracting
`constraints_ncvoter.zip` here creates `ncvoter/clean/fastadc_10-2.txt`.
Download the named assets, since GitHub's automatic source archives contain
the code at the release tag.

| Dataset | DC files | Inputs and injected noise levels (%) |
| --- | ---: | --- |
| Airport | 50 | Clean, 0.5, 1, 5 |
| COMPAS | 76 | Clean, 0.5, 1, 3, 5, 7, 10 |
| Flight-short | 4 | Naturally dirty |
| Flights | 41 | Clean, 0.5, 1, 5 |
| Food | 50 | Clean, 0.5, 1, 5 |
| Hospital-1k | 5 | Naturally dirty |
| Hospital | 98 | Clean, 0.5, 1, 3, 5, 7, 10, 20 |
| NCVoter | 50 | Clean, 0.5, 1, 5 |
| Tax | 4 | Clean |

Coverage varies by discovery method, approximation and seed. Use only
available files and match each noisy set to its corresponding data instance.

### COMPAS

The clean folder contains exact Hydra and FastADC at ε = 0, 0.01 and 0.001.
The noisy folders contain FastADC at ε = 0, 0.1, 0.01 and 0.001 for each
of the six noise levels and each seed (7, 31 and 42). Use one file per run.

Ranking counts include all discovered DCs. Filtering input counts exclude
single-predicate DCs. The archive provides a single set per configuration
and seed. For overlapping files with equivalent constraints, the original
release order is preserved to keep source IDs stable.
