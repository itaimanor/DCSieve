#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Memory-bounded conflict-graph solvers for pairwise independent repair."""
from __future__ import print_function

import heapq
import random
import logging
import time
import itertools

LOG = logging.getLogger('dc_independent_ru')


class CompactGraph(object):
    def __init__(self, adjacency=None, n_edges=0, max_vertex=-1):
        self.adj = adjacency or {}
        self.n_edges = int(n_edges)
        self.max_vertex = int(max_vertex)


def _popcount(value):
    # Python 3.7 compatible replacement for int.bit_count().
    return value.bit_count() if hasattr(value, 'bit_count') else bin(int(value)).count('1')


def _iter_neighbors(mask):
    mask = int(mask)
    while mask:
        lsb = mask & -mask
        yield lsb.bit_length() - 1
        mask ^= lsb


def build_compact_graph(edges, num_vertices=None):
    adj = {}; n_edges = 0; max_vertex = -1
    for u, v in edges:
        u = int(u); v = int(v)
        if u == v:
            continue
        if u > v:
            u, v = v, u
        bit_v = 1 << v
        old = adj.get(u, 0)
        if old & bit_v:
            continue
        adj[u] = old | bit_v
        adj[v] = adj.get(v, 0) | (1 << u)
        n_edges += 1
        if v > max_vertex:
            max_vertex = v
    if num_vertices is not None:
        max_vertex = max(max_vertex, int(num_vertices) - 1)
    return CompactGraph(adj, n_edges, max_vertex)


class PackedGraphBuilder:
    """Dense bit-packed union; 15k tuples require ~28 MB, not Python edge objects."""
    def __init__(self, n):
        import numpy as np
        self.n = int(n)
        self.matrix = np.zeros((n, (n+7)//8), dtype=np.uint8)

    def add(self, rows):
        import numpy as np
        arr = np.asarray(rows, dtype=np.int64).reshape(-1, 2)
        if not len(arr): return
        if arr.min() < 0 or arr.max() >= self.n:
            raise ValueError('Conflict edge outside effective dataset')
        u, v = arr[:,0], arr[:,1]
        keep = u != v; u, v = u[keep], v[keep]
        np.bitwise_or.at(self.matrix, (u, v//8), (1 << (v%8)).astype(np.uint8))
        np.bitwise_or.at(self.matrix, (v, u//8), (1 << (u%8)).astype(np.uint8))

    def finish(self):
        adj = {}
        for u, row in enumerate(self.matrix):
            mask = int.from_bytes(row.tobytes(), 'little')
            if mask: adj[u] = mask
        return CompactGraph(adj, sum(_popcount(v) for v in adj.values())//2, self.n-1)


def build_graph_batched(edges, num_vertices, max_bytes=256*1024*1024):
    if num_vertices is None or num_vertices*((num_vertices+7)//8) > max_bytes:
        return build_compact_graph(edges, num_vertices)
    builder = PackedGraphBuilder(num_vertices)
    while True:
        batch = list(itertools.islice(edges, 100000))
        if not batch: break
        builder.add(batch)
    return builder.finish()


def iter_graph_edges(graph, vertices_mask=None):
    if vertices_mask is None:
        for u in sorted(graph.adj):
            mask = graph.adj[u] & ~((1 << (u + 1)) - 1)
            for v in _iter_neighbors(mask):
                yield u, v
    else:
        vm = int(vertices_mask)
        for u in sorted(graph.adj):
            if not (vm & (1 << u)):
                continue
            mask = graph.adj[u] & vm & ~((1 << (u + 1)) - 1)
            for v in _iter_neighbors(mask):
                yield u, v


def _component_masks(graph):
    unvisited = 0
    for v in graph.adj:
        unvisited |= 1 << int(v)
    comps = []
    while unvisited:
        b = unvisited & -unvisited
        start = b.bit_length() - 1
        stack = [start]; unvisited &= ~b; comp = 0
        while stack:
            x = stack.pop(); bx = 1 << x
            if comp & bx:
                continue
            comp |= bx
            neigh = graph.adj.get(x, 0) & unvisited
            while neigh:
                nb = neigh & -neigh; y = nb.bit_length() - 1
                unvisited &= ~nb; stack.append(y); neigh ^= nb
        comps.append(comp)
    return comps


def _mask_vertices(mask):
    return list(_iter_neighbors(mask))


def _solution_key(sol, weights):
    return (len(sol), sum(weights.get(v, v + 1) for v in sol), tuple(sorted(sol)))


def _branch_exact_small(edges, weights):
    edges = frozenset((min(int(u), int(v)), max(int(u), int(v))) for u, v in edges if int(u) != int(v))
    memo = {}
    def solve(es):
        if not es:
            return frozenset()
        if es in memo:
            return memo[es]
        u, v = next(iter(es))
        su = frozenset([u]) | solve(frozenset(e for e in es if u not in e))
        sv = frozenset([v]) | solve(frozenset(e for e in es if v not in e))
        ans = su if _solution_key(su, weights) <= _solution_key(sv, weights) else sv
        memo[es] = ans
        return ans
    return set(solve(edges))


def _z3_exact_component(graph, component_mask, timeout_ms=None, weights=None):
    vertices = _mask_vertices(component_mask)
    try:
        from z3 import Bool, If, Optimize, Or, Sum, sat, is_true
    except ImportError:
        edge_count = sum(1 for _ in iter_graph_edges(graph, component_mask))
        if edge_count <= 60:
            return _branch_exact_small(iter_graph_edges(graph, component_mask), weights or {})
        raise RuntimeError('z3-solver is required for exact repair on nontrivial graphs.')
    xs = dict((v, Bool('del_{}'.format(v))) for v in vertices)
    opt = Optimize()
    if timeout_ms is not None:
        opt.set(timeout=int(timeout_ms))
    for u, v in iter_graph_edges(graph, component_mask):
        # Do not use BoolRef | BoolRef: older z3 Python bindings do not support it reliably.
        opt.add(Or(xs[int(u)], xs[int(v)]))
    objectives = [opt.minimize(Sum([If(xs[v], 1, 0) for v in vertices]))]
    if weights:
        objectives.append(opt.minimize(Sum([If(xs[v], int(weights.get(v, v + 1)), 0) for v in vertices])))
    result = opt.check()
    if result != sat:
        raise RuntimeError('Z3 failed to find an exact repair: {}'.format(result))
    if any(str(obj.lower()) != str(obj.upper()) for obj in objectives):
        raise RuntimeError("Z3 returned a feasible repair without proving optimality.")
    model = opt.model()
    return set(v for v in vertices if is_true(model.eval(xs[v], model_completion=True)))


def exact_vertex_cover(graph, timeout_ms=None, use_components=True, tie_break='rid', tie_seed=45, exact_max_edges=0):
    if graph.n_edges == 0:
        return set(), 'exact_empty'
    if int(exact_max_edges or 0) > 0 and graph.n_edges > int(exact_max_edges):
        raise RuntimeError('Exact graph has {:,} edges, above --exact-max-edges {:,}.'.format(graph.n_edges, int(exact_max_edges)))
    verts = sorted(graph.adj.keys())
    if tie_break == 'random':
        rng = random.Random(int(tie_seed)); shuffled = list(verts); rng.shuffle(shuffled)
        weights = dict((v, i + 1) for i, v in enumerate(shuffled))
    elif tie_break == 'rid':
        weights = dict((v, i + 1) for i, v in enumerate(verts))
    else:
        weights = None
    comps = _component_masks(graph) if use_components else [sum((1 << v) for v in verts)]
    deleted = set()
    for cmask in comps:
        deleted.update(_z3_exact_component(graph, cmask, timeout_ms=timeout_ms, weights=weights))
    return deleted, 'exact_optimal'


def greedy_vertex_cover(graph, tie_break='rid', tie_seed=45):
    if graph.n_edges == 0:
        return set(), 'greedy_empty'
    active = 0
    for v in graph.adj:
        active |= 1 << v
    rng = random.Random(int(tie_seed)); random_rank = {}
    if tie_break == 'random':
        order = list(graph.adj.keys()); rng.shuffle(order); random_rank = dict((v, i) for i, v in enumerate(order))
    heap = []
    for v, neigh in graph.adj.items():
        deg = _popcount(neigh & active); tie = random_rank.get(v, v) if tie_break == 'random' else v
        heapq.heappush(heap, (-deg, tie, v))
    deleted = set(); remaining_edges = int(graph.n_edges)
    while remaining_edges > 0:
        chosen = None; chosen_degree = 0
        while heap:
            neg_deg, _, v = heapq.heappop(heap)
            if not (active & (1 << v)):
                continue
            current = _popcount(graph.adj.get(v, 0) & active)
            if current != -neg_deg:
                tie = random_rank.get(v, v) if tie_break == 'random' else v
                heapq.heappush(heap, (-current, tie, v)); continue
            if current > 0:
                chosen, chosen_degree = v, current; break
        if chosen is None:
            break
        deleted.add(chosen); active &= ~(1 << chosen); remaining_edges -= chosen_degree
    return deleted, 'greedy_cover'


def verify_cover(graph, deleted):
    deleted_mask = 0
    for v in deleted:
        deleted_mask |= 1 << int(v)
    for u, neighbors in graph.adj.items():
        if deleted_mask & (1 << u):
            continue
        if neighbors & ~deleted_mask:
            return False
    return True


def solve_repair(edges, strategy='exact', timeout_ms=None, use_components=True,
                 tie_break='rid', tie_seed=45, num_vertices=None, exact_max_edges=0, exact_backend='bitset', bounds_path=None):
    started = time.monotonic()
    graph = edges if isinstance(edges, CompactGraph) else build_graph_batched(iter(edges), num_vertices)
    graph_seconds = time.monotonic()-started
    LOG.info('Union graph ready: %d active vertices, %d distinct edges, %.2fs', len(graph.adj), graph.n_edges, graph_seconds)
    reporter = None
    started = time.monotonic()
    if strategy == 'exact':
        import hashlib
        h = hashlib.sha256()
        for v, neighbors in sorted(graph.adj.items()):
            width = (neighbors.bit_length()+7)//8
            h.update(str(v).encode('ascii')+b':'+str(width).encode('ascii')+b':')
            h.update(neighbors.to_bytes(width,'little'))
        fingerprint=h.hexdigest()
        LOG.info('Canonical conflict graph SHA256: %s',fingerprint)
        if bounds_path is not None:
            from independent_ru.bounds import BoundsReporter
            total=max(graph.max_vertex+1, num_vertices or 0)
            reporter=BoundsReporter(bounds_path,graph,exact_backend,total,started,fingerprint)
    try:
        if reporter:
            deadline=None if timeout_ms is None else started+timeout_ms/1000.0
            reporter.initialize(graph,deadline)
        remaining=None if timeout_ms is None else max(0,int(timeout_ms-(time.monotonic()-started)*1000))
        if remaining == 0 and graph.n_edges and strategy=='exact':raise TimeoutError('Deadline before exact search')
        if strategy == 'exact':
            if exact_max_edges and graph.n_edges > exact_max_edges:
                raise RuntimeError('Exact graph exceeds --exact-max-edges')
            if exact_backend == 'z3':
                deleted, status = exact_vertex_cover(graph, remaining, use_components, tie_break, tie_seed, exact_max_edges)
            elif exact_backend == 'rc2':
                from independent_ru.rc2_solver import exact_rc2_cover
                deleted = exact_rc2_cover(graph, remaining, tie_break, tie_seed, use_components, reporter=reporter)
                status = 'exact_optimal' if graph.n_edges else 'exact_empty'
            elif exact_backend in ('bitset','bitset_optimized','bitset_native','highs'):
                from independent_ru.fast_solver import exact_cover
                deleted = exact_cover(graph, remaining, use_components, tie_break, tie_seed, backend=exact_backend,reporter=reporter)
                status = 'exact_optimal' if graph.n_edges else 'exact_empty'
            else: raise ValueError('Unknown exact backend')
        elif strategy == 'greedy':
            deleted, status = greedy_vertex_cover(graph, tie_break, tie_seed)
        else:
            raise ValueError('Unknown strategy {}'.format(strategy))
        if not verify_cover(graph, deleted):
            raise RuntimeError('Repair solver returned a non-cover')
        if reporter:
            reporter.refresh()
            optimal=reporter.total-len(deleted)
            reporter.update(optimal,optimal,'exact_result_verified',force=True,status='exact_completed')
    except BaseException as exc:
        if reporter:
            reporter.refresh()
            reporter.update(reporter.lo,reporter.hi,'solver_stopped',force=True,status='timeout' if isinstance(exc,TimeoutError) else 'error')
        raise
    return {'deleted_rids': sorted(deleted), 'solver_status': status,
            'n_deleted': len(deleted), 'n_edges': int(graph.n_edges), 'cover_verified': True, 'graph_build_seconds': graph_seconds, 'optimization_seconds': time.monotonic()-started}
