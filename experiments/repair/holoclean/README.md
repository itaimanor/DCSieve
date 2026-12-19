# HoloClean cell repair

Follow the [shared setup](../README.md) first. This directory contains the
1.1.1 evaluation wrapper and a patch for [HoloClean](https://github.com/HoloClean/holoclean).
Keep the upstream checkout in a separate directory named `holoclean`.

## Install

```bash
HC="$REPAIR/holoclean"
ROOT="$WORK/holoclean"
git clone https://github.com/HoloClean/holoclean.git "$ROOT"
git -C "$ROOT" checkout --detach d4f5929a8e4d92d4f41eb058c04c96cdcb0af767
git -C "$ROOT" apply --check "$HC/compatibility.patch"
git -C "$ROOT" apply "$HC/compatibility.patch"
"$PY37" -m venv "$WORK/hc37"
HPY="$WORK/hc37/bin/python"
"$HPY" -m pip install pip==24.0 setuptools==67.8.0 wheel==0.42.0
"$HPY" -m pip install -r "$HC/requirements.txt"
"$HPY" -m pip install --index-url https://download.pytorch.org/whl/cpu torch==1.13.1+cpu
```

The patch makes the database port configurable through `PGPORT`, checks
the parser's operation result against `None` and excludes the pandas index
from records in domain generation and naive Bayes estimation.

The published pyitlib 0.2.0 source joins its pandas and NumPy requirements
because of a missing comma. Repair that line locally before installation.
The commands below use GNU sed and modify only the dependency declaration.

```bash
mkdir -p "$WORK/build"
curl -fsSL https://files.pythonhosted.org/packages/34/58/f55476cc2c74e461b43c35aa656473eb0820405ae0d37d7f982508db9fd2/pyitlib-0.2.0.tar.gz -o "$WORK/build/pyitlib.tar.gz"
tar -xzf "$WORK/build/pyitlib.tar.gz" -C "$WORK/build"
sed -i "s/'pandas>=0.20.2'\$/'pandas>=0.20.2',/" "$WORK/build/pyitlib-0.2.0/setup.py"
"$HPY" -m pip install --no-deps "$WORK/build/pyitlib-0.2.0"
"$HPY" -m pip check
"$HPY" "$HC/holoclean_repair_evaluate.py" --help
```

## Run

Use the role and database from the shared setup. Keep the port consistent
with any existing `PGPORT` setting. The seed controls the model independently
of the seed used to corrupt the data.

```bash
read -rs -p 'hc_repair password: ' HC_DB_PASSWORD; echo
export HC_DB_PASSWORD
"$HPY" "$HC/holoclean_repair_evaluate.py" \
  --repo-root "$ROOT" --dirty "$DIRTY" --clean "$CLEAN" --constraints "$DCS" \
  --out "outputs/repair/$RUN/holoclean" --dataset-name repair_eval \
  --db-host 127.0.0.1 --db-port 5432 --db-user hc_repair --db-name hc_eval \
  --detectors violation --featurizers init,occur,freq,constraint \
  --init-weight 1 --occur-weight 1 --freq-weight 1 --constraint-weight 1 \
  --seed 45 --epochs 10 --learning-rate 0.001 --weight-decay 0.01 \
  --batch-size 1 --threads 1 --timeout 180000 --weak-label-thresh 0.99 \
  --domain-thresh-1 0 --domain-thresh-2 0 --max-domain 10000 \
  --cor-strength 0.6 --nb-cor-strength 0.8 --ignore-cols _tid_ \
  --save-cell-details -v
unset HC_DB_PASSWORD
```

Use `summary.csv` for cell-level repair precision, recall, F1 and the count of
harmed clean cells. Correct repairs are erroneous cells restored to the
reference value. Precision divides correct repairs by changed cells and recall
divides them by originally erroneous cells. Inspect `repaired.csv`,
`cell_details.csv` and `metadata.json` for individual changes and run settings.
