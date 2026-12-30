# Discovered Denial Constraints

The discovered denial constraint (DC) sets used in the experimental evaluation are distributed as dataset-specific ZIP archives.

## Download

The archives are available in the [Discovered Denial Constraint Sets release](https://github.com/itaimanor/DCSieve/releases/tag/constraints-v1.0).

Choose a dataset from the [coverage table](#archive-coverage). Download its
ZIP to the repository root and extract it into `constraints/`. For example,
the following command prepares the NCVoter folder.

```sh
python -m zipfile -e constraints_ncvoter.zip constraints
```

[SHA256SUMS](SHA256SUMS) lists SHA-256 digests for all ten release assets.
To check a download before extraction, compare its entry with the output
of `certutil -hashfile constraints_ncvoter.zip SHA256` on Windows,
`sha256sum constraints_ncvoter.zip` on Linux or
`shasum -a 256 constraints_ncvoter.zip` on macOS.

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

Noise levels are expressed as percentages. The noise seeds are 7, 31 and 42.

## Archive coverage

The nine dataset archives contain 378 DC files. The links below download
the named assets directly. GitHub's automatic source archives contain the
code at the release tag. The [sampling supplement](#runtime-and-sampling)
adds six files beyond the counts below.

| Dataset | DC files | Inputs and injected noise levels (%) |
| --- | ---: | --- |
| [Airport](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_airport.zip) | 50 | Clean, 0.5, 1, 5 |
| [COMPAS](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_compas.zip) | 76 | Clean, 0.5, 1, 3, 5, 7, 10 |
| [Flight-short](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_flight-short.zip) | 4 | Naturally dirty |
| [Flights](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_flight.zip) | 41 | Clean, 0.5, 1, 5 |
| [Food](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_food.zip) | 50 | Clean, 0.5, 1, 5 |
| [Hospital-1k](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_hospital-1k.zip) | 5 | Naturally dirty |
| [Hospital](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_hospital.zip) | 98 | Clean, 0.5, 1, 3, 5, 7, 10, 20 |
| [NCVoter](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_ncvoter.zip) | 50 | Clean, 0.5, 1, 5 |
| [Tax](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_tax.zip) | 4 | Clean |

Coverage varies by discovery method, approximation and seed. Use only
available files and match each noisy set to its corresponding data instance.

### Counting candidates

A discovered file can include single-predicate DCs. DCSieve records these
in `single_predicate.csv` and excludes them from both ranking and filtering.
For example, `ncvoter/clean/fastadc_10-2.txt` contains 518 discovered DCs,
six of which have a single predicate. The ranking therefore has 512 rows.
Keep the original file order so the source IDs in the audit remain valid.

### COMPAS

The clean folder contains exact Hydra and FastADC at ε = 0, 0.01 and 0.001.
The noisy folders contain FastADC at ε = 0, 0.1, 0.01 and 0.001 for each
of the six noise levels and each seed (7, 31 and 42). Use one file per run.

## Runtime and sampling

For Section 5.4, extract [DCSieve_sampling_constraints.zip](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/DCSieve_sampling_constraints.zip)
into `constraints/` alongside the dataset archives. It adds clean FastADC
sets for COMPAS (ε = 10⁻¹, 10⁻⁵, 10⁻⁷) and Hospital (ε = 10⁻⁴, 10⁻⁵, 10⁻⁶).
For example, `compas/clean/fastadc_10-5.txt` is the COMPAS input for Figure 8.

- **Figure 8, number of DCs.** Fix the data at 30,000 COMPAS rows or
  15,000 Flights rows. Use nested random subsets of the clean DCs at
  ε = 10⁻⁵ for COMPAS and ε = 10⁻¹ for Flights.
- **Figure 9, number of tuples.** Use the [Flights archive](https://github.com/itaimanor/DCSieve/releases/download/constraints-v1.0/constraints_flight.zip)
  and its two fixed inputs, `flight/clean/fastadc_0.txt` and
  `flight/clean/fastadc_10-1.txt`. Sample the full 499,308-row
  `data/datasets/flight/flights.csv` in steps of 20,000 from 20,000 to
  300,000 rows. Use seeds 7, 31 and 42. The largest runs can take days.
- **Ranking stability.** For nested row samples, draw one permutation per
  seed and take progressively longer prefixes. Score each prepared CSV
  with `--sample-rows 0`. Reusing a seed with different `--sample-rows`
  values alone does not guarantee nested samples.

These are the inputs and sampling procedures. The CLI runs one setting
at a time and writes timing details to `runtime.json`. See the
[dataset guide](../data/README.md#compas-manual-download) for limitations
on reconstructing the COMPAS instance.
