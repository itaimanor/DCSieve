# MuSe-Independent tuple-deletion repair

Follow the [shared setup](../README.md) first. This is the standalone 1.1.7
implementation for one relation and two tuple variables. It implements
[Gilad et al.'s independent semantics](https://github.com/amirgilad/On-Multiple-Semantics-for-Declarative-Database-Repairs)
directly. Each conflicting pair gives an edge. The complement of a maximum
independent set is a minimum vertex cover, whose tuples are deleted.

## Install

```bash
IND="$REPAIR/independent"
"$PY37" -m venv "$WORK/ind37"
IPY="$WORK/ind37/bin/python"
"$IPY" -m pip install pip==24.0 setuptools==67.8.0 wheel==0.42.0
"$IPY" -m pip install -r "$IND/requirements.txt"
g++ --version
"$IPY" "$IND/dc_independent_repair_utility.py" --help
```

The native backend compiles the bundled C++14 source on first use. The
`independent_ru` directory must be writable. Set `CXX` to select another
compatible compiler. The requirements cover the native command below.
Optional Z3, SAT and MILP backends have separate dependencies.

## Run

Enter the role password at the prompt below.

```bash
read -rs -p 'ind_repair password: ' PGPASSWORD; echo
export PGPASSWORD
"$IPY" "$IND/dc_independent_repair_utility.py" \
  --dirty "$DIRTY" --clean "$CLEAN" --constraints "$DCS" \
  --out "outputs/repair/$RUN/independent" \
  --db-url postgresql://ind_repair@127.0.0.1:5432/ind_eval \
  --table repair_input --modes set --set-tests full \
  --ranking-analysis none --set-quality-metric none --dc-pool-mode all \
  --strategy exact --exact-backend bitset_native --edge-storage direct \
  --pair-mode semantic --tie-break rid --repair-repeats 1 --workers 1 \
  --save-deleted-sets
unset PGPASSWORD
```

Here `full` uses every DC in the supplied file, including when that file is
already filtered. PostgreSQL materializes violations. The native solver
selects deletions. Check `runtime_summary.csv` for solver status before using
`set_results_detailed.csv`. A timeout does not certify an exact repair.

Deletion precision is the fraction of deleted tuples that were corrupt.
Deletion recall is the fraction of corrupt tuples deleted. Their harmonic mean
is `deletion_f1`. The fraction of originally clean tuples deleted is
`clean_tuple_damage_rate`. See `run_config.json` for run settings.
