#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Oracle construction and deletion-classification metrics."""
from __future__ import print_function

import math

import numpy as np
import pandas as pd

from .common import safe_ratio

SUMMARY_METRICS = [
    'deletion_precision','deletion_recall','deletion_f1','clean_tuple_damage_rate',
    'balanced_accuracy','mcc','jaccard','corrupt_cell_removal_recall',
    'clean_cell_collateral_loss_rate','data_retention_rate','net_tuple_utility',
    'n_deleted','true_corrupt_tuples','tp_deleted_corrupt','fp_deleted_clean'
]
ALL_METRICS = [
    'n_rows','n_deleted','n_retained','true_corrupt_tuples','true_clean_tuples',
    'tp_deleted_corrupt','fp_deleted_clean','fn_retained_corrupt','tn_retained_clean',
    'deletion_precision','deletion_recall','deletion_f1','deletion_accuracy','specificity',
    'clean_tuple_damage_rate','false_discovery_rate','false_negative_rate','negative_predictive_value',
    'balanced_accuracy','mcc','jaccard','deletion_rate','data_retention_rate','net_tuple_utility',
    'corrupt_cells_total','clean_cells_total','corrupt_cells_deleted','clean_cells_deleted',
    'corrupt_cell_removal_recall','clean_cell_collateral_loss_rate','deleted_cell_error_fraction',
    'scope_attribute_count'
]
HIGHER_IS_BETTER = set([
    'deletion_precision','deletion_recall','deletion_f1','deletion_accuracy','specificity',
    'negative_predictive_value','balanced_accuracy','mcc','jaccard','data_retention_rate',
    'net_tuple_utility','corrupt_cell_removal_recall','deleted_cell_error_fraction'
])
LOWER_IS_BETTER = set([
    'clean_tuple_damage_rate','false_discovery_rate','false_negative_rate','deletion_rate',
    'clean_cell_collateral_loss_rate','n_deleted','fp_deleted_clean','fn_retained_corrupt','clean_cells_deleted'
])


def _canon_value(value, null_token='<NULL>', strip_strings=False, case_insensitive=False):
    try:
        if pd.isna(value): return null_token
    except Exception:
        pass
    text = str(value)
    if strip_strings: text = text.strip()
    if case_insensitive: text = text.casefold()
    return text


def build_tuple_oracle(dirty, clean, columns, null_token='<NULL>', strip_strings=False, case_insensitive=False):
    columns = list(columns)
    if len(dirty) != len(clean): raise ValueError('Dirty/clean row counts differ in oracle.')
    n = len(dirty); bad_mask = np.zeros(n, dtype=bool); bad_cells = np.zeros(n, dtype=np.int64)
    rows = []
    for i in range(n):
        bad_cols = []
        for col in columns:
            a = _canon_value(dirty.iloc[i][col], null_token, strip_strings, case_insensitive)
            b = _canon_value(clean.iloc[i][col], null_token, strip_strings, case_insensitive)
            if a != b: bad_cols.append(col)
        bad_cells[i] = len(bad_cols); bad_mask[i] = bool(bad_cols)
        rows.append({'__rid__':i,'is_corrupt_tuple':int(bool(bad_cols)),'corrupt_cell_count':len(bad_cols),
                     'clean_cell_count':max(0,len(columns)-len(bad_cols)),'corrupt_columns':'|'.join(bad_cols)})
    clean_cells = np.asarray([len(columns)]*n, dtype=np.int64) - bad_cells
    return {'columns':columns,'bad_mask':bad_mask,'bad_cells':bad_cells,'clean_cells':clean_cells,
            'rows':rows,'n_rows':n,'bad_cells_total':int(bad_cells.sum()),'clean_cells_total':int(clean_cells.sum())}


def compute_deletion_metrics(deleted_rids, oracle):
    n = int(oracle['n_rows']); deleted = np.zeros(n, dtype=bool)
    for rid in deleted_rids:
        rid = int(rid)
        if rid < 0 or rid >= n: raise ValueError('Deleted RID {} outside 0..{}'.format(rid,n-1))
        deleted[rid] = True
    bad = np.asarray(oracle['bad_mask'],dtype=bool); good = ~bad
    tp = int(np.sum(deleted & bad)); fp = int(np.sum(deleted & good))
    fn = int(np.sum((~deleted) & bad)); tn = int(np.sum((~deleted) & good))
    precision = safe_ratio(tp,tp+fp,0.0); recall = safe_ratio(tp,tp+fn,0.0)
    f1 = safe_ratio(2.0*precision*recall, precision+recall, 0.0)
    specificity = safe_ratio(tn,tn+fp,0.0); npv = safe_ratio(tn,tn+fn,0.0)
    denom = math.sqrt(float((tp+fp)*(tp+fn)*(tn+fp)*(tn+fn)))
    mcc = 0.0 if denom == 0 else float(tp*tn-fp*fn)/denom
    bad_cells = np.asarray(oracle['bad_cells'],dtype=np.int64)
    clean_cells = np.asarray(oracle['clean_cells'],dtype=np.int64)
    bad_del = int(bad_cells[deleted].sum()); clean_del = int(clean_cells[deleted].sum())
    total_deleted_cells = bad_del + clean_del
    return {
        'n_rows':n,'n_deleted':int(deleted.sum()),'n_retained':int((~deleted).sum()),
        'true_corrupt_tuples':int(bad.sum()),'true_clean_tuples':int(good.sum()),
        'tp_deleted_corrupt':tp,'fp_deleted_clean':fp,'fn_retained_corrupt':fn,'tn_retained_clean':tn,
        'deletion_precision':precision,'deletion_recall':recall,'deletion_f1':f1,
        'deletion_accuracy':safe_ratio(tp+tn,n,0.0),'specificity':specificity,
        'clean_tuple_damage_rate':safe_ratio(fp,int(good.sum()),0.0),
        'false_discovery_rate':safe_ratio(fp,tp+fp,0.0),
        'false_negative_rate':safe_ratio(fn,tp+fn,0.0),'negative_predictive_value':npv,
        'balanced_accuracy':0.5*(recall+specificity),'mcc':mcc,
        'jaccard':safe_ratio(tp,tp+fp+fn,0.0),'deletion_rate':safe_ratio(int(deleted.sum()),n,0.0),
        'data_retention_rate':safe_ratio(int((~deleted).sum()),n,0.0),
        # Signed, size-normalized benefit: +1/n for each corrupt tuple deleted, -1/n for each clean tuple deleted.
        'net_tuple_utility':safe_ratio(tp-fp,n,0.0),
        'corrupt_cells_total':int(oracle['bad_cells_total']),'clean_cells_total':int(oracle['clean_cells_total']),
        'corrupt_cells_deleted':bad_del,'clean_cells_deleted':clean_del,
        'corrupt_cell_removal_recall':safe_ratio(bad_del,int(oracle['bad_cells_total']),0.0),
        'clean_cell_collateral_loss_rate':safe_ratio(clean_del,int(oracle['clean_cells_total']),0.0),
        'deleted_cell_error_fraction':safe_ratio(bad_del,total_deleted_cells,0.0),
        'scope_attribute_count':len(oracle['columns'])
    }


def oriented_delta(with_value, without_value, metric):
    if with_value is None or without_value is None: return None
    a, b = float(with_value), float(without_value)
    if metric in LOWER_IS_BETTER: return b-a
    return a-b
