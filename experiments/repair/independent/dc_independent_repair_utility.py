#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Ranked DC repair-utility benchmark under independent tuple-deletion semantics.

Python 3.7 compatible. For one-table pairwise DCs, each violating tuple pair is an
edge in a conflict graph; an independent repair is a minimum tuple set hitting every
edge, i.e. a minimum vertex cover. Clean-vs-dirty differences are used only as an
external evaluation oracle and never to choose the repair.
"""
from __future__ import print_function

import argparse
import concurrent.futures as futures
import logging
import math
import os
import sys
import time
from collections import defaultdict

import numpy as np
import pandas as pd

from independent_ru.common import (
    compact_json, configure_logging, ensure_dir, file_sha256, normalize_choice_list,
    parse_csv_list, parse_int_ranges, parse_key_value_csv, parse_ks, prepare_output_dir,
    safe_name, stable_hash, write_csv, write_json,
)
from independent_ru.dc import (
    extract_attributes, load_rankings, ranking_for_pool, read_constraints,
    resolve_score_columns, score_values_for_constraints, select_constraint_pool,
    validate_constraint_columns,
)
from independent_ru.db import (
    connect, create_indexes, iter_union_edges, load_dataframe_to_postgres,
    materialize_all_edges_to_cache, materialize_direct_union, remove_edge_cache, make_table_name, drop_working_table,
)
from independent_ru.metrics import (
    ALL_METRICS, HIGHER_IS_BETTER, LOWER_IS_BETTER, SUMMARY_METRICS,
    build_tuple_oracle, compute_deletion_metrics, oriented_delta,
)
from independent_ru.solver import solve_repair

VERSION = '1.1.7'
LOG = logging.getLogger('dc_independent_ru')
SET_TESTS = ['top','bottom','random','full','none','golden']
INDIVIDUAL_TESTS = ['individual','addition','removal']
SCOPES = ['all_attributes','dc_relevant']


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description='Evaluate ranked DC sets with independent-semantics tuple-deletion repair.',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument('--version', action='version', version='%(prog)s {}'.format(VERSION))

    io = p.add_argument_group('Inputs and output')
    io.add_argument('--dirty', required=True, help='Dirty/corrupted CSV repaired by tuple deletion.')
    io.add_argument('--clean', required=True, help='Aligned clean reference CSV, used only for evaluation.')
    io.add_argument('--constraints', required=True, help='HoloClean-format pairwise DC file, one DC per non-comment line.')
    io.add_argument('--rankings','--scores', dest='rankings', default=None, help='CSV containing DC IDs/text and ranking scores; optional for unranked set-only tests.')
    io.add_argument('--golden-constraints', default=None, help='Optional manually validated DC file.')
    io.add_argument('--out', required=True, help='Output folder.')
    io.add_argument('--override', action='store_true')
    io.add_argument('--modes', default='set,individual', help='set, individual, or all.')

    rank = p.add_argument_group('Ranking and initial DC pool')
    rank.add_argument('--ranking-id-column','--dc-id-column', dest='ranking_id_column', default='dc_id')
    rank.add_argument('--ranking-dc-column', default='dc')
    rank.add_argument('--ranking-id-base', choices=['auto','0','1'], default='auto')
    rank.add_argument('--score-columns','--score-column', dest='score_columns', default='all', help='Comma-separated scores, or all.')
    rank.add_argument('--score-directions', default='', help='e.g. suppression:desc,error:asc')
    rank.add_argument('--score-order', choices=['desc','asc'], default=None, help='Convenience direction when exactly one score is selected.')
    rank.add_argument('--missing-score', choices=['error','drop','bottom'], default='error')
    rank.add_argument('--dc-pool-mode', choices=['all','top','random','ids'], default='all')
    rank.add_argument('--dc-pool-k', type=int, default=None)
    rank.add_argument('--dc-pool-ids', default='')
    rank.add_argument('--dc-pool-seed', type=int, default=45)

    sets = p.add_argument_group('Ranked-set validation')
    sets.add_argument('--set-tests', default='all', help='top,bottom,random,full,none,golden, or all')
    sets.add_argument('--ks', default='1,5,10,20,all')
    sets.add_argument('--random-repeats', type=int, default=20)
    sets.add_argument('--random-seed', type=int, default=24680)
    sets.add_argument('--random-subset-mode', choices=['nested','independent'], default='nested')
    sets.add_argument('--set-quality-metric', default='deletion_f1', help='Metric used for set-curve ranking analysis; use none to disable.')
    sets.add_argument('--ranking-analysis', default='all', help='set,individual,all,none')

    ind = p.add_argument_group('Individual-DC validation')
    ind.add_argument('--individual-tests', default='all', help='individual,addition,removal,or all')
    ind.add_argument('--utility-metric', default='deletion_f1')
    ind.add_argument('--individual-ranking-ks', default='1,5,10,20,all')
    ind.add_argument('--addition-base-mode', choices=['none','pool','top','random','ids','golden'], default='none')
    ind.add_argument('--addition-base-k', type=int, default=None)
    ind.add_argument('--addition-base-ids', default='')
    ind.add_argument('--addition-base-score', default=None)
    ind.add_argument('--addition-base-seed', type=int, default=13579)
    ind.add_argument('--removal-base-mode', choices=['pool','top','random','ids','golden'], default='pool')
    ind.add_argument('--removal-base-k', type=int, default=None)
    ind.add_argument('--removal-base-ids', default='')
    ind.add_argument('--removal-base-score', default=None)
    ind.add_argument('--removal-base-seed', type=int, default=97531)

    data = p.add_argument_group('Dirty/clean oracle and sampling')
    data.add_argument('--sample-rows', type=int, default=None)
    data.add_argument('--sample-mode', choices=['random','head'], default='random')
    data.add_argument('--sample-seed','--seed', dest='sample_seed', type=int, default=45)
    data.add_argument('--id-cols','--row-id-column', dest='id_cols', default='', help='Stable row-key columns for dirty/clean alignment.')
    data.add_argument('--metric-cols', default='', help='Columns used to decide whether a tuple is truly corrupt. Default: all non-ID/non-ignored columns.')
    data.add_argument('--ignore-cols', default='_tid_,__rid__')
    data.add_argument('--metric-scopes', default='all_attributes,dc_relevant')
    data.add_argument('--null-token', default='<NULL>')
    data.add_argument('--strip-strings', action='store_true')
    data.add_argument('--case-insensitive', action='store_true')
    data.add_argument('--encoding', default='utf-8-sig')
    data.add_argument('--delimiter', default=',')

    rep = p.add_argument_group('Independent repair')
    rep.add_argument('--strategy', choices=['exact','greedy'], default='exact')
    rep.add_argument('--timeout-ms', type=int, default=None, help='Exact solver timeout in milliseconds; bitset and RC2 backends apply it to the entire optimization.')
    rep.add_argument('--exact-backend', choices=['bitset','bitset_optimized','bitset_native','rc2','highs','z3'], default='bitset_native', help='Native exact bitset (default), legacy Python bitsets, RC2 MaxSAT, optional HiGHS or Z3.')
    rep.add_argument('--edge-storage', choices=['auto','direct','sqlite'], default='auto', help='Direct packed union for one distinct nonempty DC subset; SQLite for multiple subsets or cache retention.')
    rep.add_argument('--pair-mode', choices=['semantic','ordered','unordered'], default='semantic',
                     help='semantic/ordered evaluate all ordered tuple assignments then canonicalize conflict edges; unordered is only safe for tuple-swap-symmetric DCs.')
    rep.add_argument('--tie-break', choices=['rid','random','none'], default='rid', help='Deterministic or seeded search ordering for bitset/HiGHS; secondary objective for Z3.')
    rep.add_argument('--repair-repeats', type=int, default=1, help='Repeat repairs with different tie seeds; useful with --tie-break random.')
    rep.add_argument('--repair-seed', type=int, default=45)
    rep.add_argument('--workers', type=int, default=1, help='Parallel repair solvers. Start with 1 on Windows.')
    rep.add_argument('--keep-edge-cache', action='store_true',
                     help='Retain the SQLite conflict-edge cache even after a successful run.')
    rep.add_argument('--edge-fetch-size', type=int, default=50000)
    rep.add_argument('--edge-insert-batch-size', type=int, default=50000)
    rep.add_argument('--exact-max-edges', type=int, default=0, help='0 means no explicit exact-solver edge ceiling.')
    rep.add_argument('--no-components', action='store_true')
    rep.add_argument('--save-deleted-sets', action='store_true')

    db = p.add_argument_group('PostgreSQL backend')
    db.add_argument('--table', default='auto', help='Session-local temporary table name; auto uses SLURM IDs and a random suffix.')
    db.add_argument('--db-url', required=True)
    db.add_argument('--schema', default='pg_temp', help='Legacy option; all working tables now use pg_temp.')
    db.add_argument('--numeric-columns', default='', help='Comma-separated columns forced to numeric SQL type.')
    db.add_argument('--text-columns', default='', help='Comma-separated columns forced to text, e.g. identifiers.')
    db.add_argument('--skip-indexes', action='store_true')

    p.add_argument('-v','--verbose', action='count', default=0, help='Increase logging detail; supports -vvv.')
    return p.parse_args(argv)


def unique_records(records):
    out=[]; seen=set()
    for rec in records:
        did=int(rec['dc_id'])
        if did not in seen: seen.add(did); out.append(rec)
    return out


def prepare_paired_data(args, out_dir):
    dirty = pd.read_csv(args.dirty, dtype=str, encoding=args.encoding, sep=args.delimiter, low_memory=False, keep_default_na=False, na_values=['', args.null_token])
    clean = pd.read_csv(args.clean, dtype=str, encoding=args.encoding, sep=args.delimiter, low_memory=False, keep_default_na=False, na_values=['', args.null_token])
    dirty.columns=[str(c) for c in dirty.columns]; clean.columns=[str(c) for c in clean.columns]
    if set(dirty.columns) != set(clean.columns):
        raise ValueError('Dirty/clean columns differ. Missing clean={}, missing dirty={}'.format(
            sorted(set(dirty.columns)-set(clean.columns)), sorted(set(clean.columns)-set(dirty.columns))))
    clean=clean[dirty.columns]
    id_cols=parse_csv_list(args.id_cols)
    if id_cols:
        for df,name in ((dirty,'dirty'),(clean,'clean')):
            missing=[c for c in id_cols if c not in df.columns]
            if missing: raise ValueError('{} missing ID columns {}'.format(name,missing))
            if df.duplicated(id_cols).any(): raise ValueError('{} has duplicate ID keys'.format(name))
        dindex=dirty.set_index(id_cols,drop=False); cindex=clean.set_index(id_cols,drop=False)
        missing_keys=dindex.index.difference(cindex.index); extra_keys=cindex.index.difference(dindex.index)
        if len(missing_keys) or len(extra_keys): raise ValueError('Dirty/clean ID keys differ.')
        clean=cindex.reindex(dindex.index).reset_index(drop=True); dirty=dindex.reset_index(drop=True)
    else:
        if len(dirty)!=len(clean): raise ValueError('Without --id-cols dirty and clean must have equal row counts.')
        dirty=dirty.reset_index(drop=True); clean=clean.reset_index(drop=True)

    original_n=len(dirty); selected=np.arange(original_n)
    if args.sample_rows is not None and 0<int(args.sample_rows)<original_n:
        n=int(args.sample_rows)
        if args.sample_mode=='head': selected=np.arange(n)
        else:
            rng=np.random.RandomState(int(args.sample_seed)); selected=np.sort(rng.choice(original_n,size=n,replace=False))
        dirty=dirty.iloc[selected].reset_index(drop=True); clean=clean.iloc[selected].reset_index(drop=True)
    prep=ensure_dir(os.path.join(out_dir,'prepared_data'))
    dirty_path=os.path.join(prep,'dirty_effective.csv'); clean_path=os.path.join(prep,'clean_effective.csv')
    dirty.to_csv(dirty_path,index=False); clean.to_csv(clean_path,index=False)
    pd.DataFrame({'effective_row':np.arange(len(selected)),'original_row':selected}).to_csv(os.path.join(prep,'row_sample_map.csv'),index=False)
    metric_cols=parse_csv_list(args.metric_cols); ignore=set(parse_csv_list(args.ignore_cols))|set(id_cols)
    if metric_cols:
        miss=[c for c in metric_cols if c not in dirty.columns]
        if miss: raise ValueError('Unknown --metric-cols {}'.format(miss))
    else:
        metric_cols=[c for c in dirty.columns if c not in ignore]
    if not metric_cols: raise ValueError('No metric columns remain after exclusions.')
    return dirty,clean,dirty_path,clean_path,metric_cols,{
        'original_rows':int(original_n),'effective_rows':int(len(dirty)),
        'sample_mode':args.sample_mode if len(dirty)<original_n else 'all','sample_seed':int(args.sample_seed),
        'selected_original_rows':[int(x) for x in selected.tolist()] if len(selected)<=5000 else 'written to prepared_data/row_sample_map.csv'}


def load_golden(path, all_constraints):
    if not path: return []
    gold=read_constraints(path); by_text=dict((r['dc'].replace(' ',''),r) for r in all_constraints)
    next_id=max([int(r['dc_id']) for r in all_constraints]+[0])+1; out=[]
    for rec in gold:
        key=rec['dc'].replace(' ','')
        if key in by_text: out.append(dict(by_text[key]))
        else:
            item=dict(rec); item['dc_id']=next_id; next_id+=1; out.append(item)
    return out


def prepare_individual_pool_scores(pool, score_values, scores, directions, missing_policy):
    missing_by_score={}
    for score in scores:
        missing_by_score[score]=[int(r['dc_id']) for r in pool if score_values.get(int(r['dc_id']),{}).get(score) is None]
    missing_ids=sorted(set(x for vals in missing_by_score.values() for x in vals))
    if not missing_ids: return list(pool),missing_by_score
    if missing_policy=='error': raise ValueError('Individual validation requires scores for every target DC. Missing {}'.format(missing_by_score))
    if missing_policy=='drop':
        keep=[r for r in pool if int(r['dc_id']) not in set(missing_ids)]
        if not keep: raise ValueError('--missing-score drop removed every target DC')
        return keep,missing_by_score
    for score in scores:
        finite=[float(score_values[int(r['dc_id'])][score]) for r in pool if score_values.get(int(r['dc_id']),{}).get(score) is not None]
        if finite:
            fill=min(finite)-max(1.0,abs(min(finite))*0.01) if directions.get(score,'desc')=='desc' else max(finite)+max(1.0,abs(max(finite))*0.01)
        else: fill=0.0
        for did in missing_by_score[score]: score_values.setdefault(int(did),{})[score]=float(fill)
    return list(pool),missing_by_score


def make_base_records(mode,pool,golden,rankings,score_col,direction,k,ids,seed,missing_score):
    if mode=='none': return []
    if mode=='pool': return list(pool)
    if mode=='golden':
        if not golden: raise ValueError('golden base requires --golden-constraints')
        return list(golden)
    if mode=='top':
        if not k or int(k)<=0: raise ValueError('top base requires base K')
        return ranking_for_pool(rankings,pool,score_col,direction,missing_score)[:min(int(k),len(pool))]
    if mode=='random':
        if not k or int(k)<=0: raise ValueError('random base requires base K')
        rng=np.random.RandomState(int(seed)); idx=sorted(rng.choice(len(pool),size=min(int(k),len(pool)),replace=False).tolist())
        return [pool[int(i)] for i in idx]
    if mode=='ids':
        req=parse_int_ranges(ids); by=dict((int(r['dc_id']),r) for r in pool); miss=[x for x in req if x not in by]
        if miss: raise ValueError('Base IDs outside pool {}'.format(miss))
        return [by[x] for x in req]
    raise ValueError('Unsupported base mode {}'.format(mode))


def build_set_contexts(args,pool,golden,rankings,scores,directions,repair_seeds):
    tests=normalize_choice_list(args.set_tests,SET_TESTS,all_values=SET_TESTS,label='set test')
    if 'golden' in tests and not golden: tests.remove('golden'); LOG.warning('Skipping golden set test: no --golden-constraints')
    ks=parse_ks(args.ks,len(pool)); contexts=[]
    def add(test,subset,seed,ranking=None,k=None,repeat=None,direction=None):
        contexts.append({'test':test,'subset':unique_records(subset),'repair_seed':seed,'ranking':ranking,'k':k,'repeat':repeat,'score_direction':direction})
    for seed in repair_seeds:
        if 'none' in tests: add('none',[],seed,k=0)
        if 'full' in tests: add('full',pool,seed,k=len(pool))
        if 'golden' in tests: add('golden',golden,seed,k=len(golden))
        for score in scores:
            direction=directions.get(score,'desc'); ordered=ranking_for_pool(rankings,pool,score,direction,args.missing_score)
            if 'top' in tests:
                for k in parse_ks(args.ks,len(ordered)) if ordered else []: add('top',ordered[:k],seed,ranking=score,k=k,direction=direction)
            if 'bottom' in tests:
                rev=list(reversed(ordered))
                for k in parse_ks(args.ks,len(rev)) if rev else []: add('bottom',rev[:k],seed,ranking=score,k=k,direction=direction)
        if 'random' in tests:
            for repeat in range(1,max(1,int(args.random_repeats))+1):
                if args.random_subset_mode=='nested':
                    rng=np.random.RandomState(int(args.random_seed)+repeat-1)
                    perm=rng.permutation(len(pool)).tolist()
                else:
                    perm=None
                for k in ks:
                    if perm is not None:
                        idx=perm[:k]
                    else:
                        # Independent, reproducible draw for this exact (repeat, k).
                        # This mirrors the candidate-prediction benchmark rather than
                        # making the k=10 draw depend on whether k=1/k=5 were requested.
                        krng=np.random.RandomState(int(args.random_seed)+1000003*int(k)+7919*int(repeat))
                        idx=krng.choice(len(pool),size=k,replace=False).tolist()
                    add('random',[pool[int(i)] for i in idx],seed,ranking='random',k=k,repeat=repeat)
    return contexts


def build_individual_comparisons(args,pool,golden,rankings,scores,directions,repair_seeds):
    tests=normalize_choice_list(args.individual_tests,INDIVIDUAL_TESTS,all_values=INDIVIDUAL_TESTS,label='individual test')
    first=scores[0]; add_score=args.addition_base_score or first; rem_score=args.removal_base_score or first
    if add_score not in scores or rem_score not in scores: raise ValueError('Addition/removal base score must be included in --score-columns')
    addition_base=make_base_records(args.addition_base_mode,pool,golden,rankings,add_score,directions.get(add_score,'desc'),args.addition_base_k,args.addition_base_ids,args.addition_base_seed,args.missing_score) if 'addition' in tests else []
    removal_base=make_base_records(args.removal_base_mode,pool,golden,rankings,rem_score,directions.get(rem_score,'desc'),args.removal_base_k,args.removal_base_ids,args.removal_base_seed,args.missing_score) if 'removal' in tests else []
    out=[]
    for seed in repair_seeds:
        for target in pool:
            if 'individual' in tests:
                out.append({'test':'individual','target':target,'without':[],'with':[target],'repair_seed':seed})
            if 'addition' in tests:
                without=unique_records(addition_base); with_=unique_records(addition_base+[target])
                out.append({'test':'addition','target':target,'without':without,'with':with_,'repair_seed':seed})
            if 'removal' in tests:
                with_=unique_records(removal_base); without=[r for r in with_ if int(r['dc_id'])!=int(target['dc_id'])]
                out.append({'test':'removal','target':target,'without':without,'with':with_,'repair_seed':seed,
                            'target_in_base':int(any(int(r['dc_id'])==int(target['dc_id']) for r in with_))})
    return out


def _solve_job(payload, direct_graph=None):
    key,cache_path,strategy,timeout_ms,use_components,tie_break,num_vertices,fetch_size,exact_max_edges,exact_backend=payload[:10]
    bounds_path=payload[10] if len(payload)>10 else None
    ids,seed=key; started=time.time()
    LOG.info("Preparing union graph for %d DCs",len(ids))
    edges=direct_graph if direct_graph is not None and ids else iter_union_edges(cache_path,ids,fetch_size=fetch_size)
    try:
        res=solve_repair(edges,strategy=strategy,timeout_ms=timeout_ms,use_components=use_components,
                         tie_break=tie_break,tie_seed=seed,num_vertices=num_vertices,exact_max_edges=exact_max_edges,exact_backend=exact_backend,bounds_path=bounds_path)
    finally:
        close=getattr(edges,'close',None)
        if close is not None:
            close()
    res['solver_seconds']=time.time()-started
    return key,res


def _empty_metrics():
    return dict((m,None) for m in ALL_METRICS)


def evaluate_result(args,dirty,clean,metric_cols,subset,target,result,oracle_cache,scopes):
    out={}
    if 'all_attributes' in scopes:
        key=('all',tuple(metric_cols))
        if key not in oracle_cache:
            oracle_cache[key]=build_tuple_oracle(dirty,clean,metric_cols,args.null_token,args.strip_strings,args.case_insensitive)
        out['all_attributes']=compute_deletion_metrics(result['deleted_rids'],oracle_cache[key])
    if 'dc_relevant' in scopes:
        attrs=extract_attributes([target]) if target is not None else extract_attributes(subset)
        attrs=[a for a in attrs if a in metric_cols]
        if not attrs:
            metrics=_empty_metrics(); metrics['scope_attribute_count']=0; out['dc_relevant']=metrics
        else:
            key=('dc',tuple(sorted(attrs)))
            if key not in oracle_cache:
                oracle_cache[key]=build_tuple_oracle(dirty,clean,attrs,args.null_token,args.strip_strings,args.case_insensitive)
            out['dc_relevant']=compute_deletion_metrics(result['deleted_rids'],oracle_cache[key])
    return out


def flatten_scopes(scoped):
    row={}
    for scope,prefix in (('all_attributes','all__'),('dc_relevant','dc__')):
        for k,v in scoped.get(scope,{}).items(): row[prefix+k]=v
    return row


def aggregate_random(set_rows):
    grouped=defaultdict(list)
    for r in set_rows:
        if r.get('status')=='ok' and r.get('test')=='random': grouped[(r.get('k'),r.get('repair_seed'))].append(r)
    out=[]
    for (k,seed),rows in sorted(grouped.items(),key=lambda x:(x[0][1],x[0][0])):
        item={'mode':'set','test':'random','ranking':'random','k':k,'repair_seed':seed,'random_repeats':len(rows),'n_dcs':k}
        for m in ALL_METRICS:
            vals=[float(r[m]) for r in rows if r.get(m) is not None and not (isinstance(r.get(m),float) and math.isnan(r[m]))]
            if vals:
                mean=float(np.mean(vals)); std=float(np.std(vals,ddof=1)) if len(vals)>1 else 0.0
                item[m]=mean; item[m+'_std']=std; item[m+'_ci95_low']=mean-1.96*std/math.sqrt(len(vals)); item[m+'_ci95_high']=mean+1.96*std/math.sqrt(len(vals))
        out.append(item)
    return out


def _rankdata(values):
    return pd.Series(list(values),dtype=float).rank(method='average').to_numpy(dtype=float)


def spearman(x,y):
    if len(x)<2: return None
    rx,ry=_rankdata(x),_rankdata(y)
    if np.std(rx)==0 or np.std(ry)==0: return 0.0
    return float(np.corrcoef(rx,ry)[0,1])


def kendall_tau_b(x,y):
    n=len(x)
    if n<2: return None
    concord=discord=tie_x=tie_y=0
    for i in range(n-1):
        for j in range(i+1,n):
            dx=(x[i]>x[j])-(x[i]<x[j]); dy=(y[i]>y[j])-(y[i]<y[j])
            if dx==0 and dy==0: continue
            if dx==0: tie_x+=1
            elif dy==0: tie_y+=1
            elif dx==dy: concord+=1
            else: discord+=1
    denom=math.sqrt(float((concord+discord+tie_x)*(concord+discord+tie_y)))
    return 0.0 if denom==0 else float(concord-discord)/denom


def precision_positive_at_k(scores,utility,k,direction):
    order=sorted(range(len(scores)),key=lambda i:((-scores[i] if direction=='desc' else scores[i]),i))[:int(k)]
    if not order: return None
    return float(sum(1 for i in order if utility[i]>0.0))/len(order)


def ndcg_at_k(scores,utility,k,direction):
    k=min(int(k),len(scores)); order=sorted(range(len(scores)),key=lambda i:((-scores[i] if direction=='desc' else scores[i]),i))[:k]
    gains=[max(0.0,float(utility[i])) for i in order]
    ideal=sorted([max(0.0,float(u)) for u in utility],reverse=True)[:k]
    def dcg(vals): return sum((2.0**v-1.0)/math.log(i+2,2) for i,v in enumerate(vals))
    ideal_dcg=dcg(ideal)
    return 0.0 if ideal_dcg<=0 else dcg(gains)/ideal_dcg


def set_ranking_quality(set_rows,quality_metric,random_summary,pool_size):
    if quality_metric=='none': return []
    lower=quality_metric in LOWER_IS_BETTER; random_by=dict(((int(r['k']),int(r['repair_seed'])),r) for r in random_summary)
    groups=defaultdict(list); no_dc={}
    for r in set_rows:
        if r.get('status')!='ok': continue
        if r.get('test')=='none': no_dc[int(r['repair_seed'])]=r
        if r.get('test')=='top' and r.get('ranking'): groups[(r['ranking'],int(r['repair_seed']))].append(r)
    out=[]
    for (ranking,seed),rows in groups.items():
        rows=sorted(rows,key=lambda r:int(r['k'])); points=[]
        if seed in no_dc and no_dc[seed].get(quality_metric) is not None: points.append((0.0,float(no_dc[seed][quality_metric])))
        for r in rows:
            if r.get(quality_metric) is not None: points.append((float(r['k'])/max(1.0,float(pool_size)),float(r[quality_metric])))
        if not points: continue
        xs=np.asarray([p[0] for p in points],dtype=float); ys=np.asarray([p[1] for p in points],dtype=float)
        span=float(xs[-1]-xs[0])
        auc=float(np.trapz(ys,xs)/span) if len(xs)>1 and span>0 else float(ys[-1])
        vals=[float(r[quality_metric]) for r in rows if r.get(quality_metric) is not None]
        ks=[int(r['k']) for r in rows if r.get(quality_metric) is not None]
        if not vals: continue
        best_idx=int(np.argmin(vals)) if lower else int(np.argmax(vals)); best=vals[best_idx]
        regrets=[(v-best) if lower else (best-v) for v in vals]
        improvements=[]
        for r in rows:
            rb=random_by.get((int(r['k']),seed))
            if rb and rb.get(quality_metric) is not None and r.get(quality_metric) is not None:
                improvements.append(float(rb[quality_metric])-float(r[quality_metric]) if lower else float(r[quality_metric])-float(rb[quality_metric]))
        out.append({'analysis':'set_curve','ranking':ranking,'repair_seed':seed,'quality_metric':quality_metric,
                    'quality_direction':'lower' if lower else 'higher','normalized_auc':auc,'oriented_normalized_auc':-auc if lower else auc,
                    'best_k':ks[best_idx],'best_quality':best,'mean_regret_to_best':float(np.mean(regrets)),
                    'mean_improvement_over_random':float(np.mean(improvements)) if improvements else None})
    return out


def individual_ranking_quality(ind_rows,scores,directions,score_values,ks_text):
    out=[]; grouped=defaultdict(list)
    for r in ind_rows:
        if r.get('status')=='ok' and r.get('utility') is not None:
            if r.get('test')=='removal' and int(r.get('target_in_base',1) or 0)==0:
                continue
            grouped[(r['test'],int(r['repair_seed']))].append(r)
    for (test,seed),rows in grouped.items():
        for score in scores:
            valid=sorted((r for r in rows if score_values.get(int(r['dc_id']),{}).get(score) is not None),key=lambda r:int(r['dc_id']))
            if len(valid)<2: continue
            score_arr=[float(score_values[int(r['dc_id'])][score]) for r in valid]; util=[float(r['utility']) for r in valid]
            direction=directions.get(score,'desc'); oriented=[-x for x in score_arr] if direction=='asc' else score_arr
            item={'analysis':'individual_utility','test':test,'repair_seed':seed,'ranking':score,'score_direction':direction,'n_dcs':len(valid),
                  'spearman':spearman(oriented,util),'kendall_tau_b':kendall_tau_b(oriented,util)}
            for k in parse_ks(ks_text,len(valid)):
                item['precision_positive_at_{}'.format(k)]=precision_positive_at_k(score_arr,util,k,direction)
                item['ndcg_at_{}'.format(k)]=ndcg_at_k(score_arr,util,k,direction)
            out.append(item)
    return out


def validate_args(args):
    for path,label in ((args.dirty,'dirty'),(args.clean,'clean'),(args.constraints,'constraints')):
        if not os.path.isfile(path): raise FileNotFoundError('{} file not found: {}'.format(label,path))
    if args.rankings is not None:
        if not os.path.isfile(args.rankings): raise FileNotFoundError('rankings file not found: {}'.format(args.rankings))
    else:
        modes=normalize_choice_list(args.modes,['set','individual'],all_values=['set','individual'],label='mode')
        tests=normalize_choice_list(args.set_tests,SET_TESTS,all_values=SET_TESTS,label='set test')
        if modes != ['set'] or any(t in ('top','bottom') for t in tests) or str(args.ranking_analysis).strip().lower()!='none':
            raise ValueError('Without --rankings, use --modes set, unranked --set-tests (full,none,random,golden), and --ranking-analysis none.')
        if args.score_columns != 'all' or args.score_order is not None or args.score_directions:
            raise ValueError('Ranking score options require --rankings.')
    if args.golden_constraints and not os.path.isfile(args.golden_constraints): raise FileNotFoundError(args.golden_constraints)
    if args.sample_rows is not None and args.sample_rows<2: raise ValueError('--sample-rows must be >=2')
    if args.random_repeats<1 or args.repair_repeats<1 or args.workers<1: raise ValueError('repeat/worker counts must be >=1')
    if args.timeout_ms is not None and args.timeout_ms <= 0: raise ValueError('--timeout-ms must be positive')
    if args.exact_max_edges < 0: raise ValueError('--exact-max-edges must be nonnegative')
    if args.edge_fetch_size<1 or args.edge_insert_batch_size<1: raise ValueError('edge batch sizes must be positive')
    if len(args.delimiter)!=1: raise ValueError('--delimiter must be exactly one character')
    if args.utility_metric not in ALL_METRICS: raise ValueError('Unknown --utility-metric {}'.format(args.utility_metric))
    if args.set_quality_metric!='none' and args.set_quality_metric not in ALL_METRICS: raise ValueError('Unknown --set-quality-metric {}'.format(args.set_quality_metric))


def main(argv=None):
    args=parse_args(argv); validate_args(args)
    args.out=prepare_output_dir(args.out,args.override)
    configure_logging(args.verbose,os.path.join(args.out,'run.log'))
    started=time.time(); stage_times={}
    modes=normalize_choice_list(args.modes,['set','individual'],all_values=['set','individual'],label='mode')
    scopes=normalize_choice_list(args.metric_scopes,SCOPES,all_values=SCOPES,label='metric scope')
    if 'all_attributes' not in scopes:
        raise ValueError('--metric-scopes must include all_attributes because the primary repair-utility and ranking-quality targets are defined on the full tuple-corruption oracle.')
    ranking_analyses=[] if str(args.ranking_analysis).strip().lower()=='none' else normalize_choice_list(args.ranking_analysis,['set','individual'],all_values=['set','individual'],label='ranking analysis')

    LOG.info('Loading constraints and rankings')
    all_constraints=read_constraints(args.constraints)
    pool=select_constraint_pool(all_constraints,args.dc_pool_mode,args.dc_pool_k,parse_int_ranges(args.dc_pool_ids),args.dc_pool_seed)
    rankings=load_rankings(args.rankings,all_constraints,args.ranking_id_column,args.ranking_dc_column,args.ranking_id_base) if args.rankings is not None else None
    scores=resolve_score_columns(rankings,parse_csv_list(args.score_columns),args.ranking_id_column,args.ranking_dc_column) if rankings is not None else []
    directions=dict((s,'desc') for s in scores)
    if args.score_order is not None:
        if len(scores)!=1: raise ValueError('--score-order can only be used when exactly one score column is selected.')
        directions[scores[0]]=args.score_order
    for k,v in parse_key_value_csv(args.score_directions).items():
        if k not in scores or v.lower() not in ('asc','desc'): raise ValueError('Invalid score direction {}:{}'.format(k,v))
        directions[k]=v.lower()
    score_values=score_values_for_constraints(rankings,scores) if rankings is not None else {}
    individual_pool=list(pool); missing_individual_scores={}
    if 'individual' in modes:
        individual_pool,missing_individual_scores=prepare_individual_pool_scores(pool,score_values,scores,directions,args.missing_score)
    golden=load_golden(args.golden_constraints,all_constraints)
    repair_seeds=[int(args.repair_seed)+i for i in range(int(args.repair_repeats))]
    if args.repair_repeats>1 and args.tie_break!='random': LOG.warning('--repair-repeats >1 without random tie-break normally repeats the same repair.')

    t=time.time(); dirty,clean,dirty_path,clean_path,metric_cols,sample_meta=prepare_paired_data(args,args.out); stage_times['prepare_data_seconds']=time.time()-t
    validate_constraint_columns(unique_records(pool+golden),dirty.columns)
    set_contexts=build_set_contexts(args,pool,golden,rankings,scores,directions,repair_seeds) if 'set' in modes else []
    individual=build_individual_comparisons(args,individual_pool,golden,rankings,scores,directions,repair_seeds) if 'individual' in modes else []
    required_records=unique_records(pool+golden)

    run_specs={}
    for c in set_contexts:
        ids=tuple(sorted(int(r['dc_id']) for r in c['subset'])); run_specs[(ids,int(c['repair_seed']))]=True
    for c in individual:
        ids0=tuple(sorted(int(r['dc_id']) for r in c['without'])); ids1=tuple(sorted(int(r['dc_id']) for r in c['with']))
        run_specs[(ids0,int(c['repair_seed']))]=True; run_specs[(ids1,int(c['repair_seed']))]=True
    nonempty_subsets = {ids for ids, seed in run_specs if ids}
    direct_bytes = len(dirty)*((len(dirty)+7)//8)
    direct_eligible = len(nonempty_subsets) <= 1 and direct_bytes <= 256*1024*1024 and not args.keep_edge_cache
    if args.edge_storage == 'direct' and not direct_eligible:
        raise ValueError('Direct storage requires at most one nonempty DC subset, <=256 MiB packed matrix and no --keep-edge-cache')
    use_direct = direct_eligible and args.edge_storage != 'sqlite'
    direct_graph = None
    LOG.info('Edge storage: %s; distinct nonempty subsets=%d', 'direct' if use_direct else 'sqlite',len(nonempty_subsets))
    edge_cache_path=os.path.join(args.out,'edge_cache.sqlite')
    LOG.info('Loading effective dirty table into PostgreSQL (%d rows)',len(dirty))
    t=time.time(); pg=connect(args.db_url)
    effective_schema='pg_temp'; table_name=make_table_name(args.table)
    if args.schema != effective_schema: LOG.warning('Ignoring legacy --schema %s; using session-local pg_temp',args.schema)
    LOG.info('PostgreSQL temporary working table: %s.%s',effective_schema,table_name)
    try:
        safe_table,numeric=load_dataframe_to_postgres(pg,dirty,table_name,effective_schema,parse_csv_list(args.numeric_columns),parse_csv_list(args.text_columns))
        if not args.skip_indexes:
            LOG.info('Preparing indexes used by DC self-joins'); create_indexes(pg,required_records,safe_table,effective_schema)
        if use_direct:
            edge_summary,direct_graph=materialize_direct_union(pg,required_records,next(iter(nonempty_subsets),()),safe_table,len(dirty),effective_schema,numeric,args.pair_mode,args.edge_fetch_size)
        else:
            edge_summary=materialize_all_edges_to_cache(pg,required_records,safe_table,edge_cache_path,effective_schema,numeric,args.pair_mode,args.edge_fetch_size,args.edge_insert_batch_size)
        drop_working_table(pg,safe_table)
        LOG.info("Dropped PostgreSQL temporary working table: %s",safe_table)
    finally:
        pg.close()
    stage_times['edge_materialization_seconds']=time.time()-t
    write_csv(os.path.join(args.out,'dc_edge_summary.csv'),edge_summary)

    jobs=[]
    for key in sorted(run_specs.keys(),key=lambda x:(len(x[0]),x[0],x[1])):
        ids,seed=key
        bounds_name='run_s{}_{}_{}'.format(seed,len(ids),stable_hash([seed]+list(ids),12))
        bounds_path=os.path.join(args.out,'solver_bounds',bounds_name+'.json')
        jobs.append((key,edge_cache_path,args.strategy,args.timeout_ms,not args.no_components,args.tie_break,len(dirty),args.edge_fetch_size,args.exact_max_edges,args.exact_backend,bounds_path))
    LOG.info('Solving %d unique repair graph(s)',len(jobs)); solved={}; failures=[]; t=time.time()
    if args.workers==1 or use_direct:
        for idx,payload in enumerate(jobs,start=1):
            LOG.info('Repair %d/%d: %d DCs',idx,len(jobs),len(payload[0][0]))
            try:
                key,res=_solve_job(payload,direct_graph); solved[key]=res
                LOG.info('Solved: edges=%d, deleted=%d, %.2fs',res['n_edges'],res['n_deleted'],res['solver_seconds'])
            except Exception as exc:
                failures.append({'dc_ids':compact_json(list(payload[0][0])),'repair_seed':payload[0][1],'error_type':type(exc).__name__,'error':str(exc)})
                LOG.exception('Repair failed for %s',payload[0][0])
    else:
        LOG.warning('Using %d solver workers; each process can hold one compact graph.',args.workers)
        with futures.ProcessPoolExecutor(max_workers=int(args.workers)) as executor:
            fmap=dict((executor.submit(_solve_job,p),p) for p in jobs)
            for fut in futures.as_completed(fmap):
                p=fmap[fut]
                try:
                    key,res=fut.result(); solved[key]=res
                except Exception as exc:
                    failures.append({'dc_ids':compact_json(list(p[0][0])),'repair_seed':p[0][1],'error_type':type(exc).__name__,'error':str(exc)})
    stage_times['repair_solving_seconds']=time.time()-t
    write_csv(os.path.join(args.out,'failed_runs.csv'),failures,fieldnames=None if failures else ['dc_ids','repair_seed','error_type','error'])

    deleted_root=ensure_dir(os.path.join(args.out,'deleted_sets')) if args.save_deleted_sets else None
    run_manifest=[]
    for key,res in solved.items():
        ids,seed=key; run_id='run_s{}_{}_{}'.format(seed,len(ids),stable_hash([seed]+list(ids),12)); res['run_id']=run_id
        run_manifest.append({'run_id':run_id,'repair_seed':seed,'n_dcs':len(ids),'dc_ids':compact_json(list(ids)),
                             'n_edges':res['n_edges'],'n_deleted':res['n_deleted'],'solver_status':res['solver_status'],'solver_seconds':res['solver_seconds'],'graph_build_seconds':res['graph_build_seconds'],'optimization_seconds':res['optimization_seconds']})
        if deleted_root:
            with open(os.path.join(deleted_root,run_id+'_deleted_rids.txt'),'w',encoding='utf-8') as f: f.write('\n'.join(str(x) for x in res['deleted_rids']))
    write_csv(os.path.join(args.out,'run_manifest.csv'),run_manifest)

    oracle_cache={}; all_oracle=build_tuple_oracle(dirty,clean,metric_cols,args.null_token,args.strip_strings,args.case_insensitive)
    oracle_cache[('all',tuple(metric_cols))]=all_oracle; write_csv(os.path.join(args.out,'tuple_oracle.csv'),all_oracle['rows'])

    set_rows=[]; context_manifest=[]
    for idx,c in enumerate(set_contexts,start=1):
        ids=tuple(sorted(int(r['dc_id']) for r in c['subset'])); key=(ids,int(c['repair_seed'])); res=solved.get(key)
        context_id='set_{:05d}_{}_{}_k{}_r{}_s{}'.format(idx,c['test'],c.get('ranking') or 'na',c.get('k') if c.get('k') is not None else 'na',c.get('repeat') or 'na',c['repair_seed'])
        context_manifest.append({'context_id':context_id,'mode':'set','test':c['test'],'ranking':c.get('ranking'),'k':c.get('k'),'repeat':c.get('repeat'),'repair_seed':c['repair_seed'],'dc_ids':compact_json(list(ids)),'run_id':res.get('run_id') if res else None})
        base={'context_id':context_id,'mode':'set','test':c['test'],'ranking':c.get('ranking'),'score_direction':c.get('score_direction'),'k':c.get('k'),'repeat':c.get('repeat'),'repair_seed':c['repair_seed'],'n_dcs':len(ids),'dc_ids':compact_json(list(ids))}
        if res is None: base['status']='failed'; set_rows.append(base); continue
        scoped=evaluate_result(args,dirty,clean,metric_cols,c['subset'],None,res,oracle_cache,scopes)
        base['run_id']=res['run_id']; base['n_edges']=res['n_edges']; base['solver_seconds']=res['solver_seconds']; base['status']='ok'; base.update(flatten_scopes(scoped))
        for m in ALL_METRICS: base[m]=scoped.get('all_attributes',{}).get(m)
        set_rows.append(base)

    ind_rows=[]
    for idx,c in enumerate(individual,start=1):
        target=c['target']; ids0=tuple(sorted(int(r['dc_id']) for r in c['without'])); ids1=tuple(sorted(int(r['dc_id']) for r in c['with']))
        r0=solved.get((ids0,int(c['repair_seed']))); r1=solved.get((ids1,int(c['repair_seed'])))
        context_id='ind_{:05d}_{}_dc{}_s{}'.format(idx,c['test'],target['dc_id'],c['repair_seed'])
        context_manifest.append({'context_id':context_id,'mode':'individual','test':c['test'],'dc_id':target['dc_id'],'repair_seed':c['repair_seed'],
                                 'without_dc_ids':compact_json(list(ids0)),'with_dc_ids':compact_json(list(ids1)),
                                 'without_run_id':r0.get('run_id') if r0 else None,'with_run_id':r1.get('run_id') if r1 else None})
        row={'context_id':context_id,'mode':'individual','test':c['test'],'dc_id':int(target['dc_id']),'dc':target['dc'],'repair_seed':c['repair_seed'],
             'without_dc_ids':compact_json(list(ids0)),'with_dc_ids':compact_json(list(ids1)),'target_in_base':c.get('target_in_base',1)}
        for s in scores: row['score__'+s]=score_values.get(int(target['dc_id']),{}).get(s)
        if c.get('test')=='removal' and int(c.get('target_in_base',1) or 0)==0:
            row['status']='not_in_base'; row['utility_metric']=args.utility_metric; row['utility']=None; ind_rows.append(row); continue
        if r0 is None or r1 is None: row['status']='failed'; ind_rows.append(row); continue
        s0=evaluate_result(args,dirty,clean,metric_cols,c['without'],target,r0,oracle_cache,scopes)
        s1=evaluate_result(args,dirty,clean,metric_cols,c['with'],target,r1,oracle_cache,scopes)
        row['status']='ok'; row['without_run_id']=r0['run_id']; row['with_run_id']=r1['run_id']; row['without_n_edges']=r0['n_edges']; row['with_n_edges']=r1['n_edges']
        for scope,prefix in (('all_attributes','all__'),('dc_relevant','dc__')):
            m0=s0.get(scope,{}); m1=s1.get(scope,{})
            for m in ALL_METRICS:
                row[prefix+'without__'+m]=m0.get(m); row[prefix+'with__'+m]=m1.get(m)
                row[prefix+'delta__'+m]=oriented_delta(m1.get(m),m0.get(m),m) if m1.get(m) is not None and m0.get(m) is not None else None
        row['utility_metric']=args.utility_metric
        row['utility']=oriented_delta(s1.get('all_attributes',{}).get(args.utility_metric),s0.get('all_attributes',{}).get(args.utility_metric),args.utility_metric)
        ind_rows.append(row)

    write_csv(os.path.join(args.out,'context_manifest.csv'),context_manifest)
    random_summary=aggregate_random(set_rows)
    ranking_quality=[]
    if 'set' in ranking_analyses: ranking_quality.extend(set_ranking_quality(set_rows,args.set_quality_metric,random_summary,len(pool)))
    if 'individual' in ranking_analyses: ranking_quality.extend(individual_ranking_quality(ind_rows,scores,directions,score_values,args.individual_ranking_ks))

    out_name=safe_name(os.path.basename(os.path.normpath(args.out))); summary=[]
    for r in set_rows:
        if r.get('test')=='random': continue
        item={'mode':'set','test':r.get('test'),'ranking':r.get('ranking'),'k':r.get('k'),'n_dcs':r.get('n_dcs'),'repair_seed':r.get('repair_seed'),'status':r.get('status')}
        for m in SUMMARY_METRICS: item[m]=r.get(m)
        summary.append(item)
    for r in random_summary:
        item=dict(r); item['status']='aggregate'; summary.append(item)
    for r in ind_rows:
        item={'mode':'individual','test':r.get('test'),'dc_id':r.get('dc_id'),'repair_seed':r.get('repair_seed'),'utility_metric':r.get('utility_metric'),'utility':r.get('utility'),'status':r.get('status')}
        for m in SUMMARY_METRICS: item[m]=r.get('all__with__'+m)
        summary.append(item)
    summary_path=os.path.join(args.out,'summary_{}.csv'.format(out_name)); write_csv(summary_path,summary)
    write_csv(os.path.join(args.out,'set_results_short.csv'),set_rows,fieldnames=['context_id','test','ranking','score_direction','k','repeat','repair_seed','n_dcs','status']+SUMMARY_METRICS)
    write_csv(os.path.join(args.out,'set_results_detailed.csv'),set_rows)
    write_csv(os.path.join(args.out,'individual_results_detailed.csv'),ind_rows)
    short=[]
    for r in ind_rows:
        x={'context_id':r.get('context_id'),'test':r.get('test'),'dc_id':r.get('dc_id'),'dc':r.get('dc'),'repair_seed':r.get('repair_seed'),'utility_metric':r.get('utility_metric'),'utility':r.get('utility'),'status':r.get('status'),'target_in_base':r.get('target_in_base')}
        for s in scores: x['score__'+s]=r.get('score__'+s)
        for m in ('deletion_precision','deletion_recall','deletion_f1','clean_tuple_damage_rate','mcc','net_tuple_utility'):
            x['all__with__'+m]=r.get('all__with__'+m); x['all__delta__'+m]=r.get('all__delta__'+m); x['dc__with__'+m]=r.get('dc__with__'+m); x['dc__delta__'+m]=r.get('dc__delta__'+m)
        short.append(x)
    write_csv(os.path.join(args.out,'individual_results_short.csv'),short)
    write_csv(os.path.join(args.out,'random_summary.csv'),random_summary)
    write_csv(os.path.join(args.out,'ranking_quality.csv'),ranking_quality)
    write_csv(os.path.join(args.out,'runtime_summary.csv'),run_manifest,fieldnames=['run_id','repair_seed','n_dcs','n_edges','n_deleted','solver_status','solver_seconds','graph_build_seconds','optimization_seconds'])
    stage_times['total_elapsed_seconds']=time.time()-started
    write_csv(os.path.join(args.out,'runtime_stages.csv'),[{'stage':k,'seconds':v} for k,v in stage_times.items()],fieldnames=['stage','seconds'])

    config=vars(args).copy(); config.update({'version':VERSION,'dirty_sha256':file_sha256(args.dirty),'clean_sha256':file_sha256(args.clean),
        'constraints_sha256':file_sha256(args.constraints),'rankings_sha256':file_sha256(args.rankings) if args.rankings is not None else None,'metric_columns_effective':metric_cols,
        'sample':sample_meta,'score_columns_effective':scores,'score_directions_effective':directions,'repair_seeds_effective':repair_seeds,
        'selected_pool_ids':[r['dc_id'] for r in pool],'selected_pool_size':len(pool),'individual_pool_ids':[r['dc_id'] for r in individual_pool],
        'missing_individual_scores':missing_individual_scores,'golden_size':len(golden),'postgres_table_effective':safe_table,'postgres_schema_effective':effective_schema,'postgres_table_cleanup_status':'deleted',
        'numeric_columns_effective':sorted(numeric),'edge_storage_effective':'direct' if use_direct else 'sqlite','edge_cache_path':None if use_direct else edge_cache_path,'edge_cache_bytes':os.path.getsize(edge_cache_path) if os.path.exists(edge_cache_path) else None,
        'n_unique_repair_graphs':len(run_specs),'n_failed_repairs':len(failures),'summary_path':summary_path})
    config.pop("db_url", None)
    config_path=os.path.join(args.out,'run_config.json')
    # Persist all result files and metadata before removing any cache files.
    config['edge_cache_retained']=os.path.exists(edge_cache_path)
    config['edge_cache_cleanup_status']='not_created' if use_direct else ('retained_failed_repairs' if failures else (
        'retained_by_request' if args.keep_edge_cache else 'pending'))
    write_json(config_path,config)
    if failures:
        LOG.error('%d repair graph(s) failed; partial outputs saved. See failed_runs.csv. Edge storage: %s',len(failures),config['edge_storage_effective'])
        print(summary_path)
        return 1
    if not args.keep_edge_cache and not use_direct:
        try:
            remove_edge_cache(edge_cache_path)
        except OSError:
            config['edge_cache_cleanup_status']='cleanup_failed'
            config['edge_cache_retained']=os.path.exists(edge_cache_path)
            write_json(config_path,config)
            LOG.exception('Results were saved, but edge cache cleanup failed.')
            raise
        config['edge_cache_cleanup_status']='deleted'
        config['edge_cache_retained']=False
        write_json(config_path,config)
        LOG.info('Removed edge cache: %s',edge_cache_path)
    LOG.info('Done in %.2fs. Main summary: %s',time.time()-started,summary_path)
    print(summary_path)
    return 0


if __name__=='__main__':
    sys.exit(main())
