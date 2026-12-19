#!/usr/bin/env python
# -*- coding: utf-8 -*-
from __future__ import print_function

import ast
import csv
import re
from decimal import Decimal

import numpy as np
import pandas as pd

NAMED_OPS = {
    'EQ':'=', 'EQUAL':'=', 'IQ':'<>', 'NEQ':'<>', 'UNEQ':'<>',
    'LT':'<', 'LTE':'<=', 'LE':'<=', 'LEQ':'<=',
    'GT':'>', 'GTE':'>=', 'GE':'>=', 'GEQ':'>='
}
SYMBOLIC_OPS = {'=':'=', '==':'=', '!=':'<>', '<>':'<>', '<':'<', '<=':'<=', '>':'>', '>=':'>='}
FUNC_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*$')
COL_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_\- .]*)$')
SYM_RE = re.compile(r'^(.+?)\s*(<=|>=|!=|<>|==|=|<|>)\s*(.+)$')


def _split_args(text):
    return next(csv.reader([text], skipinitialspace=True))


def _parse_literal(token):
    s = token.strip(); low = s.lower()
    if low in ('null','none','nan'):
        return True, None
    if low == 'true': return True, True
    if low == 'false': return True, False
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        try: return True, ast.literal_eval(s)
        except Exception: return True, s[1:-1]
    if re.match(r'^[-+]?\d+$', s):
        try: return True, int(s)
        except Exception: pass
    if re.match(r'^[-+]?(?:\d+\.?\d*|\d*\.\d+)(?:[eE][-+]?\d+)?$', s):
        try: return True, Decimal(s)
        except Exception: pass
    return False, None


def parse_term(token):
    s = token.strip(); literal, value = _parse_literal(s)
    if literal:
        return {'kind':'const','value':value}
    m = COL_RE.match(s)
    if not m:
        raise ValueError('Could not parse term {!r}'.format(token))
    return {'kind':'attr','var':m.group(1),'attr':m.group(2).strip()}


def parse_predicate(text):
    s = text.strip(); m = FUNC_RE.match(s)
    if m and m.group(1).upper() in NAMED_OPS:
        args = _split_args(m.group(2))
        if len(args) != 2:
            raise ValueError('Predicate must have two arguments: {!r}'.format(text))
        return {'op':NAMED_OPS[m.group(1).upper()], 'left':parse_term(args[0]), 'right':parse_term(args[1]), 'text':s}
    m = SYM_RE.match(s)
    if m:
        return {'op':SYMBOLIC_OPS[m.group(2)], 'left':parse_term(m.group(1)), 'right':parse_term(m.group(3)), 'text':s}
    raise ValueError('Could not parse predicate {!r}'.format(text))


def _split_dc(line):
    raw = line.strip().strip(';')
    if raw.startswith('!(') and raw.endswith(')'):
        raw = raw[2:-1]
    if raw.lower().startswith('not(') and raw.endswith(')'):
        raw = raw[4:-1]
    # HoloClean format uses &. The symbolic convenience form may use &&.
    parts = [x.strip() for x in raw.replace('&&','&').split('&') if x.strip()]
    vars_ = []; preds = []
    for part in parts:
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', part) and not FUNC_RE.match(part):
            vars_.append(part)
        else:
            preds.append(part)
    return vars_, preds


def parse_dc_line(line, dc_id, source_line):
    vars_, pred_parts = _split_dc(line)
    predicates = [parse_predicate(x) for x in pred_parts]
    vars_from_pred = []
    for p in predicates:
        for side in ('left','right'):
            t = p[side]
            if t.get('kind') == 'attr' and t['var'] not in vars_from_pred:
                vars_from_pred.append(t['var'])
    if not vars_:
        vars_ = vars_from_pred
    if len(vars_) != 2:
        raise NotImplementedError('DC {} uses {} tuple variables; this benchmark supports pairwise two-variable DCs only.'.format(dc_id, len(vars_)))
    for v in vars_from_pred:
        if v not in vars_:
            vars_.append(v)
    if len(set(vars_)) != 2:
        raise ValueError('DC {} must use exactly two tuple variables.'.format(dc_id))
    attrs = []
    for p in predicates:
        for side in ('left','right'):
            t = p[side]
            if t.get('kind') == 'attr' and t['attr'] not in attrs:
                attrs.append(t['attr'])
    return {'dc_id':int(dc_id), 'source_line':int(source_line), 'dc':line.strip(),
            'variables':list(vars_[:2]), 'predicates':predicates, 'attributes':attrs}


def read_constraints(path):
    out = []
    with open(path, 'r', encoding='utf-8-sig') as f:
        for source_line, raw in enumerate(f, start=1):
            line = raw.strip()
            if not line or line.startswith('#') or line.startswith('//'):
                continue
            out.append(parse_dc_line(line, len(out)+1, source_line))
    if not out:
        raise ValueError('No constraints found in {}'.format(path))
    return out


def extract_attributes(records):
    attrs = []
    for rec in records:
        for a in rec.get('attributes', []):
            if a not in attrs:
                attrs.append(a)
    return attrs


def validate_constraint_columns(records, columns):
    cols = set(str(x) for x in columns)
    missing = {}
    for rec in records:
        bad = [a for a in rec.get('attributes', []) if a not in cols]
        if bad: missing[rec['dc_id']] = bad
    if missing:
        raise ValueError('Constraint columns missing from dataset: {}'.format(missing))


def select_constraint_pool(records, mode='all', k=None, ids=None, seed=45):
    records = list(records)
    if mode == 'all': return records
    if mode == 'top':
        if not k or int(k) <= 0: raise ValueError('--dc-pool-mode top requires --dc-pool-k')
        return records[:min(int(k), len(records))]
    if mode == 'random':
        if not k or int(k) <= 0: raise ValueError('--dc-pool-mode random requires --dc-pool-k')
        rng = np.random.RandomState(int(seed)); idx = sorted(rng.choice(len(records), size=min(int(k),len(records)), replace=False).tolist())
        return [records[int(i)] for i in idx]
    if mode == 'ids':
        by = dict((int(r['dc_id']), r) for r in records); req = list(ids or [])
        miss = [x for x in req if x not in by]
        if miss: raise ValueError('Requested DC IDs do not exist: {}'.format(miss))
        return [by[x] for x in req]
    raise ValueError('Unknown pool mode {}'.format(mode))


def _normalize_dc_text(text):
    return re.sub(r'\s+', '', str(text or '')).strip(';')


def load_rankings(path, all_constraints, id_column='dc_id', dc_column='dc', id_base='auto'):
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    has_id = id_column in df.columns
    has_dc = dc_column in df.columns
    if not has_id and not has_dc:
        raise ValueError('Ranking CSV must contain {!r} and/or {!r}.'.format(id_column, dc_column))
    by_text = {}
    for rec in all_constraints:
        by_text.setdefault(_normalize_dc_text(rec['dc']), set()).add(int(rec['dc_id']))
    parsed = []
    for i, row in df.iterrows():
        raw_id = str(row.get(id_column, '')).strip() if has_id else ''
        raw_dc = str(row.get(dc_column, '')).strip() if has_dc else ''
        if raw_id and not re.fullmatch(r'[+-]?\d+(?:\.0+)?', raw_id):
            raise ValueError('Invalid ranking ID at CSV row {}: {!r}'.format(i+2, raw_id))
        did = int(raw_id.split('.')[0]) if raw_id else None
        matches = by_text.get(_normalize_dc_text(raw_dc)) if raw_dc else None
        if raw_dc and not matches:
            raise ValueError('Ranking DC text not found in constraint file at CSV row {}'.format(i+2))
        if did is None and not matches:
            raise ValueError('Ranking row {} has neither ID nor DC text'.format(i+2))
        parsed.append((row, did, matches))
    def candidate(base):
        mapped = []
        for row, did, matches in parsed:
            if did is not None:
                mapped_id = did + (1 if base == 0 else 0)
                if not 1 <= mapped_id <= len(all_constraints) or (matches is not None and mapped_id not in matches):
                    return None
            else:
                if len(matches) != 1: return None
                mapped_id = next(iter(matches))
            item = row.to_dict(); item['dc_id'] = mapped_id; item['dc'] = all_constraints[mapped_id-1]['dc']; mapped.append(item)
        return mapped
    bases = (0,1) if id_base == 'auto' else (int(id_base),)
    candidates = [c for c in (candidate(b) for b in bases) if c is not None]
    if not candidates or not candidates[0]:
        raise ValueError('Ranking IDs/text do not match the constraint file; verify the file and --ranking-id-base.')
    if len(candidates) == 2 and [x['dc_id'] for x in candidates[0]] != [x['dc_id'] for x in candidates[1]]:
        raise ValueError('Ambiguous ranking ID base; specify --ranking-id-base 0 or 1.')
    out = pd.DataFrame(candidates[0])
    if out['dc_id'].duplicated().any():
        raise ValueError('Ranking CSV contains duplicate matched DC IDs.')
    return out


def resolve_score_columns(rankings, requested, id_column='dc_id', dc_column='dc'):
    requested = list(requested or [])
    if not requested or (len(requested) == 1 and requested[0].lower() == 'all'):
        excluded = set([id_column, dc_column, 'dc_id', 'dc'])
        out = []
        for col in rankings.columns:
            if col in excluded: continue
            numeric = pd.to_numeric(rankings[col], errors='coerce')
            if numeric.notna().any(): out.append(col)
        if not out: raise ValueError('No numeric ranking score columns found.')
        return out
    miss = [c for c in requested if c not in rankings.columns]
    if miss: raise ValueError('Ranking score columns not found: {}'.format(miss))
    return requested


def ranking_for_pool(rankings, pool, score_column, direction='desc', missing='error'):
    pool_ids = [int(x['dc_id']) for x in pool]
    frame = rankings[rankings['dc_id'].isin(pool_ids)].copy()
    frame[score_column] = pd.to_numeric(frame[score_column], errors='coerce')
    present = set(int(x) for x in frame['dc_id'].tolist())
    missing_ids = sorted(set(pool_ids)-present)
    bad_ids = frame.loc[frame[score_column].isna(), 'dc_id'].astype(int).tolist()
    all_missing = sorted(set(missing_ids+bad_ids))
    if all_missing and missing == 'error':
        raise ValueError("Missing '{}' scores for DC IDs {}".format(score_column, all_missing))
    if missing == 'drop': frame = frame[frame[score_column].notna()].copy()
    elif missing == 'bottom':
        finite = frame[score_column].dropna()
        if finite.empty: fill = 0.0
        elif direction == 'desc': fill = float(finite.min()) - max(1.0, abs(float(finite.min()))*0.01)
        else: fill = float(finite.max()) + max(1.0, abs(float(finite.max()))*0.01)
        frame[score_column] = frame[score_column].fillna(fill)
        by_id = dict((int(r['dc_id']),r) for r in pool)
        for did in missing_ids:
            frame = pd.concat([frame, pd.DataFrame([{'dc_id':did,'dc':by_id[did]['dc'],score_column:fill}])], ignore_index=True, sort=False)
    ascending = direction == 'asc'
    frame = frame.sort_values([score_column,'dc_id'], ascending=[ascending,True], kind='mergesort')
    by_id = dict((int(r['dc_id']),r) for r in pool)
    return [by_id[int(x)] for x in frame['dc_id'].tolist() if int(x) in by_id]


def score_values_for_constraints(rankings, scores):
    out = {}
    for _, row in rankings.iterrows():
        did = int(row['dc_id']); out[did] = {}
        for score in scores:
            val = pd.to_numeric(pd.Series([row.get(score)]), errors='coerce').iloc[0]
            out[did][score] = None if pd.isna(val) else float(val)
    return out
