# Downstream repair

| Method | Repair operation | Evaluation unit |
| --- | --- | --- |
| [HoloClean](holoclean/README.md) | Update individual cells | Cell |
| [Independent](independent/README.md) | Delete a minimum set of tuples covering the conflicts | Tuple |

Use the same dirty CSV, aligned clean reference and DC set for both methods.
The clean table supplies evaluation labels. A cell-level F1 and a tuple-level F1
measure different events and should be compared within each method.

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

Use UTF-8 CSVs with the same column names, order and row count. Corresponding
rows must represent the same original tuple. Remove type suffixes such as
`(String)` from headers and match attribute names to the constraints.
Use one HoloClean-format DC per line. For a single-score DCSieve filter run,
use its `filtered.txt` directly. For the full or Atomicity condition, change
`DCS` to the corresponding DC text file and give `RUN` a fresh name. Keep
the data and repair settings fixed. Record an empty set separately since
HoloClean requires at least one DC.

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
