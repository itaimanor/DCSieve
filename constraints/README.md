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

Not all discovery configurations are available for every dataset.