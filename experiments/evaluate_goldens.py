#!/usr/bin/env python3
"""Evaluate a complete DCSieve ranking and optional filtering audit."""
import argparse
import csv
import json
import math
from dataclasses import replace
from pathlib import Path

from dcsieve.rank_core import canonical_dc, load_constraints, parse_dc


def dc_key(dc):
    # Historical golden sets (e.g. Tax) can differ in attribute capitalization.
    def normalize(operand):
        return replace(operand, column=operand.column.casefold()) if operand.kind == "column" else operand

    predicates = tuple(replace(p, left=normalize(p.left), right=normalize(p.right))
                       for p in dc.predicates)
    return canonical_dc(replace(dc, predicates=predicates))[0]


def candidate_keys(path):
    dcs = load_constraints(path)
    # Do not silently identify genuinely different columns of a schema.
    columns = {}
    for dc in dcs:
        for pred in dc.predicates:
            for operand in (pred.left, pred.right):
                if operand.kind == "column":
                    other = columns.setdefault(operand.column.casefold(), operand.column)
                    if other != operand.column:
                        raise ValueError(f"Ambiguous column capitalization: {other}, {operand.column}")
    return len(dcs), {dc.id: dc_key(dc) for dc in dcs if len(dc.predicates) >= 2}


def read_rows(path, keys, required):
    rows = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(required) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path}: missing columns {sorted(missing)}")
        for row in reader:
            number = int(row["dc_id"])
            if number in rows or number not in keys:
                raise ValueError(f"{path}: duplicate or unexpected DC ID {number}")
            if dc_key(parse_dc(row["constraint"], number, number)) != keys[number]:
                raise ValueError(f"{path}: DC {number} differs from the candidate file")
            rows[number] = row
    if rows.keys() != keys.keys():
        raise ValueError(f"{path}: incomplete candidate set ({len(rows)}/{len(keys)})")
    return rows


def evaluate(constraints, goldens, ranking, score_column="combined_score", audit=None):
    raw_n, keys = candidate_keys(constraints)
    golden_dcs = [dc for dc in load_constraints(goldens) if len(dc.predicates) >= 2]
    gold = {dc_key(dc): dc for dc in golden_dcs}
    if len(gold) != len(golden_dcs):
        raise ValueError("Duplicate equivalent golden DCs; resolve the reference set first")
    matches = {}
    for dc_id, key in keys.items():
        if key in gold:
            if key in matches:
                raise ValueError(f"Golden DC {gold[key].id} matches multiple candidates")
            matches[key] = dc_id

    rows = read_rows(ranking, keys, ["dc_id", "constraint", score_column])
    scores = {i: float(row[score_column]) for i, row in rows.items()}
    if any(not math.isfinite(x) for x in scores.values()):
        raise ValueError("Ranking contains a non-finite score")
    # Stable ordering matches filter_only's tie rule for an input ranking.
    ordered = sorted(rows, key=lambda i: -scores[i])
    ranks = {i: r for r, i in enumerate(ordered, 1)}
    gf, g, n = len(matches), len(gold), len(keys)
    positions = sorted(ranks[i] for i in matches.values())
    def ratio(a, b):
        return a / b if b else None

    metrics = {"discovered_total": raw_n, "ranked_candidates": n, "G": g,
               "G_f": gf, "score_column": score_column,
               "AP": ratio(sum(j / rank for j, rank in enumerate(positions, 1)), gf),
               "last_golden_rank": positions[-1] if positions else None}
    for k in sorted({5, 10, g, gf} - {0}):
        hits = [r for r in positions if r <= k]
        ideal = sum(1 / math.log2(r + 1) for r in range(1, min(k, gf) + 1))
        metrics[f"P@{k}"] = ratio(len(hits), k) if k <= n else None
        metrics[f"R@{k}"] = ratio(len(hits), gf) if k <= n else None
        metrics[f"nDCG@{k}"] = (ratio(sum(1 / math.log2(r + 1) for r in hits), ideal)
                                 if k <= n else None)

    audit_rows = None
    if audit is not None:
        audit_rows = read_rows(audit, keys, [
            "dc_id", "constraint", "filter_status", "filter_score_column",
            "filter_score_value", "implied_by_source_dc_ids", "implication_unknown"])
        valid = {"accepted", "threshold_removed", "implication_removed"}
        if any(r["filter_status"] not in valid for r in audit_rows.values()):
            raise ValueError("Unknown or incomplete filter status")
        if any(r["filter_score_column"] != score_column or
               float(r["filter_score_value"]) != scores[i] for i, r in audit_rows.items()):
            raise ValueError("Audit score values or score column differ from the ranking")
        kept = {i for i, r in audit_rows.items() if r["filter_status"] == "accepted"}
        implied = {i for i, r in audit_rows.items() if r["filter_status"] == "implication_removed"}
        for i in implied:
            witnesses = {int(s) for s in audit_rows[i]["implied_by_source_dc_ids"].split(",") if s.strip()}
            if not witnesses or not witnesses <= kept or any(ranks[w] >= ranks[i] for w in witnesses):
                raise ValueError(f"Invalid recorded implication witness for DC {i}")
        direct = len(set(matches.values()) & kept)
        indirect = len(set(matches.values()) & implied)
        metrics["filtering"] = {
            "threshold_passed": len(kept) + len(implied), "output_size": len(kept),
            "direct_goldens": direct, "implied_goldens": indirect,
            "reduction": ratio(n - len(kept), n), "precision": ratio(direct, len(kept)),
            "recall": ratio(direct, gf), "implied_recall": ratio(direct + indirect, gf),
            "unknown_smt_checks": sum(int(r["implication_unknown"]) for r in audit_rows.values()),
        }

    details = []
    for key, dc in gold.items():
        i = matches.get(key)
        details.append({"golden_id": dc.id, "golden_constraint": dc.original,
                        "dc_id": i, "rank": ranks.get(i), "score": scores.get(i),
                        "filter_status": (audit_rows[i]["filter_status"] if i is not None and audit_rows
                                          else "not_discovered" if i is None else "")})
    return metrics, details


def make_figures(metrics, details, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    def save(fig, name):
        for ext in ("png", "pdf"):
            fig.savefig(out / f"{name}.{ext}", dpi=160, bbox_inches="tight")
        plt.close(fig)

    n, gf = metrics["ranked_candidates"], metrics["G_f"]
    positions = sorted(d["rank"] for d in details if d["rank"] is not None)
    fig, ax = plt.subplots(figsize=(6, 3.4), layout="constrained")
    ax.step([0, *positions, n], [0, *range(1, gf + 1), gf],
            where="post", color="#246a9c", lw=2.2, label="DCSieve")
    ax.step([0, *range(1, gf + 1), n], [0, *range(1, gf + 1), gf],
            where="post", color="#777777", linestyle="--", label="Ideal")
    if positions:
        ax.scatter(positions, range(1, gf + 1), s=22, color="#246a9c", zorder=3)
    ax.set(xlabel="Ranking prefix length", ylabel="Discovered goldens retrieved",
           xlim=(0, max(n, 1)), ylim=(0, max(1, gf * 1.08)))
    ax.legend(frameon=False, loc="lower right")
    ax.grid(axis="y", alpha=.2)
    save(fig, "ranking_quality")
    if "filtering" in metrics:
        f = metrics["filtering"]
        fig, (a, b) = plt.subplots(1, 2, figsize=(7.7, 3.4), layout="constrained")
        counts = [n, f["threshold_passed"], f["output_size"]]
        bars = a.bar(["Input", "Threshold", "Filtered"], counts,
                     color=["#a7afb8", "#6f9dbb", "#246a9c"])
        a.bar_label(bars, padding=3, fontsize=10)
        a.set(ylabel="Number of DCs", ylim=(0, max(1, max(counts) * 1.18)))
        values = [f[k] for k in ("precision", "recall", "implied_recall")]
        bars = b.bar(["Precision", "Recall", "Implied\nrecall"], [v or 0 for v in values],
                     color=["#246a9c", "#5b92b8", "#58a18d"])
        b.bar_label(bars, labels=["N/A" if v is None else f"{v:.2f}" for v in values], padding=3)
        b.set(ylim=(0, 1.15), ylabel="Quality")
        for axis in (a, b):
            axis.grid(axis="y", alpha=.2)
            axis.set_axisbelow(True)
        save(fig, "filtering_quality")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--constraints", type=Path, required=True, help="Original discovered DC file")
    p.add_argument("--goldens", type=Path, required=True)
    p.add_argument("--ranking", type=Path, required=True, help="Complete ranked.csv")
    p.add_argument("--score-column", default="combined_score")
    p.add_argument("--audit", type=Path, help="Complete audit.csv for the same score")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--plot", action="store_true", help="Generate PDF and PNG figures (requires matplotlib)")
    a = p.parse_args()
    metrics, details = evaluate(a.constraints, a.goldens, a.ranking, a.score_column, a.audit)
    a.out.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(metrics, indent=2, allow_nan=False)
    (a.out / "metrics.json").write_text(rendered + "\n", encoding="utf-8")
    with (a.out / "golden_matches.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["golden_id", "golden_constraint", "dc_id",
                                                "rank", "score", "filter_status"])
        writer.writeheader()
        writer.writerows(details)
    if a.plot:
        make_figures(metrics, details, a.out)
    print(rendered)


if __name__ == "__main__":
    main()
