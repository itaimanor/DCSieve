# Regression fixture

`q4_reference.csv` is the compact ranking produced on `examples/toy.csv` and
`examples/constraints.txt` by the original Q4 global-histogram implementation
(version 2.1.0-q4, before packaging), with its original settings:

- Python 3.13.5, NumPy 2.2.4, pandas 2.2.3 (matching the experiment environment)
- all 50 tuples, 100,000 draws, seed 42, Beta(1,1), alpha 0.05
- global evidence, auto ordering, one worker, suppression threshold 0

The SHA-256 hashes of all six original modules matched the experimental sources.

The regression test compares the original column values, not timing fields,
and accepts small floating-point differences. The data and DCs are synthetic.
