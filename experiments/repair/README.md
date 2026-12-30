# Downstream repair

| Method | Repair operation | Evaluation unit |
| --- | --- | --- |
| [HoloClean](holoclean/README.md) | Update individual cells | Cell |
| [MuSe-Independent](independent/README.md) | Delete a minimum set of tuples covering the conflicts | Tuple |

Use the same dirty CSV, aligned clean reference and DC set for both methods.
The clean table supplies evaluation labels. A cell-level F1 and a tuple-level F1
measure different events and should be compared within each method.

Section 5.3 compares the full discovered set with the outputs of DCSieve and
Atomicity. Its 114 configurations count noise seeds separately. For six
datasets we use two discovery settings, three noise rates and three seeds
(108 configurations). Flight-short and Hospital-1k add three settings each.
The separate size-matched comparison uses five configurations with each of
the two systems. These wrappers take the chosen DC files as inputs.

## Inputs

Start a Bash session in the DCSieve repository root. Replace the paths below
with your files and keep these variables in scope for the method-specific commands.

```bash
export CLEAN=/path/to/clean.csv
export DIRTY=/path/to/dirty.csv
export DCS=/path/to/filtered.txt
export RUN=flight_filtered
export REPAIR="$PWD/experiments/repair"
export WORK="$HOME/dcsieve-repair"
mkdir -p "$WORK"
```

Use UTF-8 CSVs with the same column names and row count. Both wrappers align columns by name. Corresponding
rows must represent the same original tuple. Remove type suffixes such as
`(String)` from headers and match attribute names to the constraints.
Use one HoloClean-format DC per line, for example
`t1&t2&EQ(t1.City,t2.City)&IQ(t1.State,t2.State)`. DCSieve preserves
the original syntax in `filtered.txt`. The released benchmark DCs already
use this format. Convert infix constraints such as those in the toy example
before passing them to HoloClean. For the full or Atomicity condition, change
`DCS` to the corresponding DC text file and give `RUN` a fresh name. Keep
the data and repair settings fixed. Record an empty set separately since
HoloClean requires at least one DC.

## Reading the repair results

| Measure | HoloClean · `summary.csv` | MuSe-Independent · `set_results_detailed.csv` |
| --- | --- | --- |
| F1 | `repair_f1` | `deletion_f1` |
| Harm | `harm_rate` | `clean_tuple_damage_rate` |
| Net benefit | `net_wrong_cell_reduction` | `tp_deleted_corrupt` minus `fp_deleted_clean` |

Net benefit counts correct changes minus harmful changes. MuSe-Independent also
reports `net_tuple_utility`, which divides this count by the total number of
input tuples. Use the count for absolute comparisons. Both have the same sign.

## Environment

The reference cluster used Linux, Python 3.7.9 in two separate environments,
PostgreSQL client 17.10 and g++ 14.2.0. Use an isolated Linux environment for
these legacy dependencies. The commands assume Python 3.7 with venv, development
headers, Git, build tools and a running local PostgreSQL server. Set
`PY37` to the Python 3.7.9 executable.

```bash
export PY37=/path/to/python3.7
"$PY37" --version
psql --version
```

Use dedicated, disposable databases. The following one-time commands assume
a local PostgreSQL administrator account named postgres. Alternatively ask
your database administrator for two empty databases owned by separate login
roles. Choose unique alphanumeric passwords to avoid URL parsing issues.

```bash
sudo -u postgres createuser --pwprompt hc_repair
sudo -u postgres createdb -O hc_repair hc_eval
sudo -u postgres createuser --pwprompt ind_repair
sudo -u postgres createdb -O ind_repair ind_eval
```

Use a fresh database for concurrent runs. Keep output directories private.
They can contain repaired values, row identifiers and local paths.
