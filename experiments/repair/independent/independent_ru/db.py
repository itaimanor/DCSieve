#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""PostgreSQL violation materialization + SQLite disk-backed per-DC edge cache."""
from __future__ import print_function

import hashlib
import logging
import os
import re
import sqlite3
import time
import uuid
from decimal import Decimal, InvalidOperation

import pandas as pd

LOG = logging.getLogger('dc_independent_ru')

try:
    import psycopg2
    from psycopg2 import sql
    from psycopg2.extras import execute_values
except ImportError:  # unit tests that only exercise SQLite/solver may still run
    psycopg2 = None; sql = None; execute_values = None


def _require_pg():
    if psycopg2 is None:
        raise RuntimeError('psycopg2-binary is required for PostgreSQL stages. Install requirements.txt')


def sanitize_table_name(name):
    value = re.sub(r'[^A-Za-z0-9_]', '_', str(name).strip()) or 'dc_independent_benchmark'
    if value[0].isdigit(): value = 't_' + value
    value = value.lower()
    return value if len(value) <= 63 else value[:46] + "_" + _hash(value, 16)


def make_table_name(requested=None):
    if requested and requested.lower() != "auto":
        return sanitize_table_name(requested)
    job = os.environ.get("SLURM_ARRAY_JOB_ID") or os.environ.get("SLURM_JOB_ID") or "local"
    task = os.environ.get("SLURM_ARRAY_TASK_ID", "0")
    return sanitize_table_name("repair_{}_{}_{}".format(job, task, uuid.uuid4().hex[:16]))


def _hash(text, n=10):
    return hashlib.md5(str(text).encode('utf-8')).hexdigest()[:n]


def _decimal(value):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError('Invalid numeric value {!r}'.format(value))
    if not d.is_finite():
        raise ValueError('Non-finite numeric value {!r}'.format(value))
    return d


def infer_numeric_columns(df, forced=None, text_columns=None):
    forced = set(forced or []); text_columns = set(text_columns or []); numeric = set()
    if forced & text_columns or (forced | text_columns) - set(df.columns):
        raise ValueError('Numeric/text column overrides overlap or reference unknown columns.')
    for col in df.columns:
        if col in text_columns: continue
        values = df[col].dropna().unique()
        if not len(values) and col not in forced: continue
        try:
            for value in values:
                if col not in forced and re.match(r'^[+-]?0[0-9]+$', str(value).strip()):
                    raise ValueError('Leading-zero identifier')
                _decimal(value)
        except ValueError:
            if col in forced: raise
            continue
        numeric.add(col)
    return numeric


def connect(db_url):
    _require_pg()
    return psycopg2.connect(db_url)


def load_dataframe_to_postgres(conn, df, table_name, schema='pg_temp', numeric_columns=None, text_columns=None):
    _require_pg(); safe_table = sanitize_table_name(table_name)
    if '__rid__' in df.columns:
        raise ValueError('Input dataframe contains reserved __rid__ column.')
    numeric = infer_numeric_columns(df, numeric_columns, text_columns)
    if schema != "pg_temp": raise ValueError("Working tables must use pg_temp.")
    columns = list(df.columns)
    with conn.cursor() as cur:
        specs = [sql.SQL('{} BIGINT').format(sql.Identifier('__rid__'))]
        for col in columns:
            typ = sql.SQL('NUMERIC') if col in numeric else sql.SQL('TEXT')
            specs.append(sql.SQL('{} {}').format(sql.Identifier(col), typ))
        cur.execute(sql.SQL('CREATE TEMP TABLE {} ({}) ON COMMIT PRESERVE ROWS').format(
            sql.Identifier(safe_table), sql.SQL(', ').join(specs)))
        insert = sql.SQL('INSERT INTO {}.{} ({}) VALUES %s').format(
            sql.Identifier(schema), sql.Identifier(safe_table),
            sql.SQL(', ').join([sql.Identifier('__rid__')] + [sql.Identifier(c) for c in columns]))
        insert_text = insert.as_string(conn)
        batch_size = 5000
        for start in range(0, len(df), batch_size):
            rows = []
            stop = min(len(df), start + batch_size)
            for rid in range(start, stop):
                row = df.iloc[rid]
                vals = [int(rid)]
                for col in columns:
                    val = row[col]
                    if pd.isna(val): vals.append(None)
                    elif col in numeric: vals.append(_decimal(val))
                    else: vals.append(str(val))
                rows.append(tuple(vals))
            execute_values(cur, insert_text, rows, page_size=batch_size)
        idx = 'idx_{}_rid'.format(_hash(safe_table, 16))
        cur.execute(sql.SQL('CREATE INDEX {} ON {}.{} ({})').format(
            sql.Identifier(idx), sql.Identifier(schema), sql.Identifier(safe_table), sql.Identifier('__rid__')))
        cur.execute(sql.SQL('ANALYZE {}.{}').format(sql.Identifier(schema), sql.Identifier(safe_table)))
    conn.commit()
    return safe_table, numeric


def drop_working_table(conn, table_name):
    # Qualify pg_temp: never drop a persistent table with the same name.
    with conn.cursor() as cur:
        cur.execute(sql.SQL('DROP TABLE {}.{}').format(sql.Identifier('pg_temp'), sql.Identifier(table_name)))
    conn.commit()


def _attributes(records):
    out = []
    for rec in records:
        for a in rec.get('attributes', []):
            if a not in out: out.append(a)
    return out


def _eq_join_attrs(rec):
    attrs = []
    for p in rec.get('predicates', []):
        l, r = p.get('left',{}), p.get('right',{})
        if p.get('op') == '=' and l.get('kind') == r.get('kind') == 'attr' and l.get('var') != r.get('var') and l.get('attr') == r.get('attr'):
            if l.get('attr') not in attrs: attrs.append(l.get('attr'))
    return attrs


def create_indexes(conn, records, table_name, schema='public'):
    _require_pg(); single = set(_attributes(records)); composites = set()
    for rec in records:
        eqs = tuple(_eq_join_attrs(rec))
        if len(eqs) > 1: composites.add(eqs)
    with conn.cursor() as cur:
        for attr in sorted(single):
            name = 'idx_{}_{}'.format(_hash(table_name, 16), _hash(attr))
            cur.execute(sql.SQL('CREATE INDEX IF NOT EXISTS {} ON {}.{} ({})').format(
                sql.Identifier(name), sql.Identifier(schema), sql.Identifier(table_name), sql.Identifier(attr)))
        for attrs in sorted(composites):
            name = 'idx_{}_eq_{}'.format(_hash(table_name, 16), _hash('|'.join(attrs)))
            cur.execute(sql.SQL('CREATE INDEX IF NOT EXISTS {} ON {}.{} ({})').format(
                sql.Identifier(name), sql.Identifier(schema), sql.Identifier(table_name),
                sql.SQL(', ').join(sql.Identifier(a) for a in attrs)))
        cur.execute(sql.SQL('ANALYZE {}.{}').format(sql.Identifier(schema), sql.Identifier(table_name)))
    conn.commit()


def _cast_constant(value, numeric):
    if value is None: return None
    if numeric:
        try: return _decimal(value)
        except Exception:
            raise ValueError('Constant {!r} cannot be compared numerically.'.format(value))
    return str(value)


def _attr_sql(term, alias_map):
    return sql.SQL('{}.{}').format(sql.Identifier(alias_map[term['var']]), sql.Identifier(term['attr']))


def predicate_to_sql(pred, alias_map, numeric_columns):
    op = pred['op']; left = pred['left']; right = pred['right']
    # SQL NULL needs IS NULL / IS NOT NULL semantics for equality-style predicates.
    if left.get('kind') == 'const' and left.get('value') is None and right.get('kind') == 'attr':
        expr = _attr_sql(right, alias_map)
        if op == '=': return sql.SQL('{} IS NULL').format(expr)
        if op == '<>': return sql.SQL('{} IS NOT NULL').format(expr)
        return sql.SQL('FALSE')
    if right.get('kind') == 'const' and right.get('value') is None and left.get('kind') == 'attr':
        expr = _attr_sql(left, alias_map)
        if op == '=': return sql.SQL('{} IS NULL').format(expr)
        if op == '<>': return sql.SQL('{} IS NOT NULL').format(expr)
        return sql.SQL('FALSE')

    if left.get('kind') == 'attr':
        lsql = _attr_sql(left, alias_map)
    else:
        numeric = right.get('kind') == 'attr' and right.get('attr') in numeric_columns
        lsql = sql.Literal(_cast_constant(left.get('value'), numeric))
    if right.get('kind') == 'attr':
        rsql = _attr_sql(right, alias_map)
    else:
        numeric = left.get('kind') == 'attr' and left.get('attr') in numeric_columns
        rsql = sql.Literal(_cast_constant(right.get('value'), numeric))
    return sql.SQL('{} {} {}').format(lsql, sql.SQL(op), rsql)


def _is_cross_eq(pred):
    l, r = pred.get('left',{}), pred.get('right',{})
    return pred.get('op') == '=' and l.get('kind') == r.get('kind') == 'attr' and l.get('var') != r.get('var')


def build_edge_query(conn, rec, table_name, schema, numeric_columns, pair_mode='semantic'):
    variables = rec.get('variables', [])
    if len(variables) != 2:
        raise NotImplementedError('Only two-variable pairwise DCs are supported.')
    alias_map = {variables[0]:'t1', variables[1]:'t2'}
    join = [] if pair_mode != 'unordered' else []
    if pair_mode == 'unordered':
        join.append(sql.SQL('t1.__rid__ < t2.__rid__'))
    else:
        join.append(sql.SQL('t1.__rid__ <> t2.__rid__'))
    where = []
    for pred in rec.get('predicates', []):
        expr = predicate_to_sql(pred, alias_map, numeric_columns)
        if _is_cross_eq(pred): join.append(expr)
        else: where.append(expr)
    if pair_mode == 'unordered':
        select = sql.SQL('SELECT DISTINCT t1.__rid__ AS u, t2.__rid__ AS v ')
    else:
        # Evaluate all ordered assignments, then canonicalize to the unordered deletion conflict edge.
        select = sql.SQL('SELECT DISTINCT LEAST(t1.__rid__,t2.__rid__) AS u, GREATEST(t1.__rid__,t2.__rid__) AS v ')
    query = select + sql.SQL('FROM {}.{} AS t1 JOIN {}.{} AS t2 ON {}').format(
        sql.Identifier(schema), sql.Identifier(table_name), sql.Identifier(schema), sql.Identifier(table_name),
        sql.SQL(' AND ').join(join))
    if where:
        query += sql.SQL(' WHERE ') + sql.SQL(' AND ').join(where)
    return query


def remove_edge_cache(path):
    """Remove only the run-owned SQLite files, after all users have closed them."""
    # SQLite normally removes these on close, but clean up any remaining sidecars.
    for suffix in ('-wal', '-shm', '-journal', ''):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


def init_edge_cache(path):
    if os.path.exists(path): os.remove(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute('CREATE TABLE edges (dc_id INTEGER NOT NULL, u INTEGER NOT NULL, v INTEGER NOT NULL, PRIMARY KEY(dc_id,u,v)) WITHOUT ROWID')
        conn.execute('CREATE TABLE edge_meta (dc_id INTEGER PRIMARY KEY, edge_count INTEGER NOT NULL, seconds REAL NOT NULL)')
        conn.commit()
    finally:
        conn.close()


def materialize_all_edges_to_cache(pg_conn, records, table_name, cache_path, schema='public',
                                   numeric_columns=None, pair_mode='semantic', fetch_size=50000,
                                   insert_batch_size=50000):
    if pair_mode not in ('semantic','ordered','unordered'):
        raise ValueError('pair_mode must be semantic, ordered, or unordered')
    init_edge_cache(cache_path); cache = sqlite3.connect(cache_path)
    summaries = []; numeric_columns = set(numeric_columns or [])
    try:
        for position, rec in enumerate(records, start=1):
            started = time.time(); did = int(rec['dc_id'])
            query = build_edge_query(pg_conn, rec, table_name, schema, numeric_columns, pair_mode)
            LOG.info('Materializing DC %d/%d (id=%d)', position, len(records), did)
            if LOG.isEnabledFor(logging.DEBUG):
                try: LOG.debug('SQL DC %d: %s', did, query.as_string(pg_conn))
                except Exception: pass
            name = 'dc_edges_{}_{}'.format(did, int(time.time()*1000) % 100000000)
            cur = pg_conn.cursor(name=name); cur.itersize = int(fetch_size)
            inserted = 0
            try:
                cur.execute(query)
                while True:
                    rows = cur.fetchmany(int(fetch_size))
                    if not rows: break
                    batch = []
                    for u, v in rows:
                        u, v = int(u), int(v)
                        if u == v: continue
                        if u > v: u, v = v, u
                        batch.append((did,u,v))
                        if len(batch) >= int(insert_batch_size):
                            before = cache.total_changes
                            cache.executemany('INSERT OR IGNORE INTO edges(dc_id,u,v) VALUES (?,?,?)', batch)
                            cache.commit(); inserted += cache.total_changes - before; batch = []
                    if batch:
                        before = cache.total_changes
                        cache.executemany('INSERT OR IGNORE INTO edges(dc_id,u,v) VALUES (?,?,?)', batch)
                        cache.commit(); inserted += cache.total_changes - before
            finally:
                cur.close()
            seconds = time.time()-started
            cache.execute('INSERT OR REPLACE INTO edge_meta(dc_id,edge_count,seconds) VALUES (?,?,?)', (did,int(inserted),float(seconds)))
            cache.commit()
            summaries.append({'dc_id':did,'dc':rec['dc'],'predicate_count':len(rec.get('predicates',[])),
                              'attribute_count':len(rec.get('attributes',[])),'violation_edges':int(inserted),'materialize_seconds':seconds})
            LOG.info('DC %d cached edges=%d in %.2fs', did, inserted, seconds)
    finally:
        cache.close()
    return summaries


def iter_union_edges(cache_path, dc_ids, fetch_size=50000):
    ids = sorted(set(int(x) for x in dc_ids))
    if not ids:
        return iter(())
    def generator():
        conn = sqlite3.connect(cache_path)
        try:
            cur = conn.cursor()
            for did in ids:
                cur.execute('SELECT u,v FROM edges WHERE dc_id=?', (did,))
                while True:
                    rows = cur.fetchmany(int(fetch_size))
                    if not rows: break
                    for u, v in rows: yield int(u), int(v)
        finally:
            conn.close()
    return generator()


def cache_edge_count(cache_path, dc_id):
    conn = sqlite3.connect(cache_path)
    try:
        row = conn.execute('SELECT edge_count FROM edge_meta WHERE dc_id=?',(int(dc_id),)).fetchone()
        return 0 if row is None else int(row[0])
    finally:
        conn.close()


def materialize_direct_union(pg_conn, records, selected_ids, table_name, num_vertices,
                             schema='pg_temp', numeric_columns=None, pair_mode='semantic', fetch_size=50000):
    """Stream SQL DISTINCT canonical pairs into one packed graph, no edge cache.

    Per-DC counts use the DISTINCT guarantee of build_edge_query. Only the
    requested union is built; summaries still cover all requested records.
    """
    from independent_ru.solver import PackedGraphBuilder
    selected = set(selected_ids); builder = PackedGraphBuilder(num_vertices)
    summaries = []; numeric_columns = set(numeric_columns or [])
    for position, rec in enumerate(records, 1):
        started = time.monotonic(); did = int(rec['dc_id']); count = 0
        LOG.info('Materializing DC %d/%d (id=%d), direct union', position, len(records), did)
        query = build_edge_query(pg_conn, rec, table_name, schema, numeric_columns, pair_mode)
        cur = pg_conn.cursor(name='direct_edges_{}'.format(position)); cur.itersize = int(fetch_size)
        try:
            cur.execute(query)
            while True:
                rows = cur.fetchmany(int(fetch_size))
                if not rows: break
                count += len(rows)
                if did in selected: builder.add(rows)
        finally:
            cur.close()
        seconds = time.monotonic()-started
        summaries.append({'dc_id':did,'dc':rec['dc'],'predicate_count':len(rec.get('predicates',[])),
                          'attribute_count':len(rec.get('attributes',[])), 'violation_edges':count,
                          'materialize_seconds':seconds})
        LOG.info('DC %d distinct edges=%d in %.2fs', did, count, seconds)
    graph = builder.finish()
    LOG.info('Direct union ready: %d active vertices, %d distinct edges',len(graph.adj),graph.n_edges)
    return summaries, graph
