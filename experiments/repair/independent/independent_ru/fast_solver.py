"""Exact cardinality-only minimum vertex cover via maximum independent set.
No clean-data oracle. Uses bitsets, safe reductions, and certified search.
"""
import logging
import random
import time

LOG = logging.getLogger('dc_independent_ru')


def bits(mask):
    while mask:
        b = mask & -mask
        yield b.bit_length() - 1
        mask ^= b


def count(mask):
    return mask.bit_count() if hasattr(mask, 'bit_count') else bin(mask).count('1')


def components(adj, mask, complement=False):
    """Components of an induced graph or its complement; each vertex visited once."""
    todo = mask
    while todo:
        frontier = todo & -todo
        todo ^= frontier
        comp = 0
        while frontier:
            b = frontier & -frontier
            frontier ^= b
            comp |= b
            v = b.bit_length() - 1
            new = todo & (~adj[v] if complement else adj[v])
            todo ^= new
            frontier |= new
        yield comp


class ExactMIS:
    def __init__(self, adj, tie_break, seed, timeout_ms, backend='bitset'):
        self.adj = adj
        self.backend = backend
        self.deadline = None if timeout_ms is None else time.monotonic() + timeout_ms / 1000.0
        self.nodes = 0
        self.order = sorted(adj)
        if tie_break == 'random':
            random.Random(seed).shuffle(self.order)
        self.rank = {v:i for i,v in enumerate(self.order)}

    def check(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError('Exact independent repair exceeded solver deadline; no optimum certified.')

    def greedy(self, mask):
        # Low conflict degree first, stable tie ordering. A feasible lower bound.
        order = sorted(bits(mask), key=lambda v:(count(self.adj[v] & mask), -self.rank[v]))
        chosen = 0
        for v in order:
            b = 1 << v
            if mask & b:
                chosen |= b
                mask &= ~(b | self.adj[v])
        return chosen

    def bipartite(self, mask):
        # Return None on an odd cycle; otherwise compute maximum matching with
        # augmenting paths. Konig's theorem certifies the resulting cover.
        root = mask & -mask
        left, right, frontier = root, 0, root
        side = 0
        while frontier:
            self.check()
            reach = 0
            for v in bits(frontier):
                reach |= self.adj[v] & mask
            if reach & (left if side == 0 else right):
                return None
            frontier = reach & ~(left | right)
            if side == 0: right |= frontier
            else: left |= frontier
            side ^= 1
        if left | right != mask:
            return None  # caller normally supplies one connected component
        ml, mr = {}, {}
        # Each BFS discovers each right vertex at most once; bitset intersections
        # avoid enumerating the entire edge set of a dense bipartite graph.
        for start in sorted(bits(left), key=lambda v:-self.rank[v]):
            self.check()
            queue = [start]; seen_r = 0; parent = {}; end = None
            for u in queue:
                available = self.adj[u] & right & ~seen_r
                seen_r |= available
                for v in bits(available):
                    parent[v] = u
                    if v not in mr:
                        end = v; break
                    queue.append(mr[v])
                if end is not None: break
            while end is not None:
                u = parent[end]; old = ml.get(u)
                ml[u] = end; mr[end] = u
                end = old
        # Alternating reachability from unmatched left vertices.
        zl = left
        for u in ml: zl &= ~(1 << u)
        queue = list(bits(zl)); zr = 0
        for u in queue:
            self.check()
            avail = self.adj[u] & right & ~zr
            if u in ml: avail &= ~(1 << ml[u])
            zr |= avail
            for v in bits(avail):
                if v in mr:
                    b = 1 << mr[v]
                    if not zl & b: zl |= b; queue.append(mr[v])
        cover = (left & ~zl) | zr
        if count(cover) != len(ml):
            raise RuntimeError('Bipartite optimality certificate mismatch')
        return mask & ~cover

    def dominate(self, mask):
        # Closed-neighborhood domination: if N[u] is a subset of N[v],
        # any independent set containing v can replace it by u. Thus exclude v.
        # Bound work per pass; missing a reduction cannot affect correctness.
        order = sorted(bits(mask), key=lambda v: count(self.adj[v] & mask))
        checks = 0; before = count(mask)
        for u in order:
            if not mask & (1 << u): continue
            closed = (self.adj[u] | (1 << u)) & mask
            for v in bits(closed & ~(1 << u)):
                if not mask & (1 << v): continue
                if not closed & ~(self.adj[v] | (1 << v)):
                    mask &= ~(1 << v)
                checks += 1
                if checks >= 1500000: break
            if checks >= 1500000: break
            self.check()
        removed = before-count(mask)
        if removed: LOG.info('Closed-neighborhood domination excluded %d vertices',removed)
        return mask

    def color(self, mask):
        # Color compatibility graph (= complement). Each color class is a
        # clique in the conflict graph, so at most one retained tuple per class.
        order, bounds = [], []
        remaining = mask; k = 0
        while remaining:
            if k % 128 == 0: self.check()
            k += 1; available = remaining
            while available:
                b = available & -available; v = b.bit_length() - 1
                order.append(v); bounds.append(k)
                remaining ^= b
                available = available & self.adj[v] & remaining
        return order, bounds

    def search(self, mask):
        best = self.greedy(mask); best_n = count(best)
        order, bound = self.color(mask)
        if not bound or bound[-1] <= best_n: return best
        # Explicit stack avoids Python recursion limits. Each frame enumerates
        # disjoint include branches; earlier candidates are removed on return.
        stack = [[mask, 0, 0, order, bound, len(order)-1]]
        while stack:
            self.check()
            frame = stack[-1]
            candidates, chosen, size, order, bound, i = frame
            if i < 0 or size + bound[i] <= best_n:
                stack.pop(); continue
            v = order[i]; b = 1 << v
            frame[5] -= 1; frame[0] &= ~b
            if not candidates & b: continue
            new = chosen | b; new_n = size + 1
            nxt = frame[0] & ~self.adj[v]
            if new_n > best_n: best, best_n = new, new_n
            if not nxt: continue
            self.nodes += 1
            if self.nodes % 10000 == 0:
                LOG.info('Exact search: %d nodes, incumbent independent set=%d', self.nodes, best_n)
            if new_n + count(nxt) <= best_n: continue
            o, c = self.color(nxt)
            if new_n + c[-1] > best_n:
                stack.append([nxt, new, new_n, o, c, len(o)-1])
        return best

    def solve(self, mask, split=True):
        # Decompose disjoint components (sum), and complement components
        # (max). Iterative task stack prevents deep alternating decomposition.
        tasks = [('solve', mask)]; results = []
        diagnostic = self.backend in ('bitset_optimized','bitset_native')
        while tasks:
            self.check()
            op, x = tasks.pop()
            if op in ('sum', 'max'):
                vals = results[-x:]; del results[-x:]
                if op == 'sum':
                    combined = 0
                    for val in vals: combined |= val
                else:
                    combined = max(vals, key=count)
                results.append(combined); continue
            if op == 'add':
                results[-1] |= x; continue
            mask = x; retained = 0
            # A leaf can always be kept in some maximum independent set;
            # remove its neighbor. Isolated vertices can always be kept.
            while mask:
                changed = False
                for v in bits(mask):
                    b = 1 << v
                    if not mask & b: continue
                    neigh = self.adj[v] & mask
                    degree = count(neigh)
                    # A simplicial vertex has a clique as its neighborhood.
                    # At most one neighbor can be retained; replacing it by v
                    # preserves cardinality. Limit checks on large neighborhoods.
                    if degree <= 1 or (degree <= 32 and all(not (neigh & ~(self.adj[u] | (1 << u))) for u in bits(neigh))):
                        retained |= b; mask &= ~(b | neigh); changed = True
                        if diagnostic: self.record_static('isolated' if degree == 0 else ('leaf' if degree == 1 else 'simplicial'), 1, degree)
                if not changed: break
                self.check()
            if not mask:
                results.append(retained); continue
            if retained: tasks.append(('add', retained))
            comps = list(components(self.adj, mask)) if split else [mask]
            if len(comps) > 1:
                if diagnostic: self.static_splits['components'] += 1
                tasks.append(('sum', len(comps))); tasks.extend(('solve', c) for c in comps); continue
            # Complement split: every cross-part pair conflicts; a retained
            # independent set must live entirely within one part.
            joins = list(components(self.adj, mask, complement=True))
            if len(joins) > 1:
                if diagnostic: self.static_splits['complement'] += 1
                tasks.append(('max', len(joins))); tasks.extend(('solve', c) for c in joins); continue
            reduced = self.dominate(mask)
            if reduced != mask:
                if diagnostic: self.record_static('domination', 0, count(mask)-count(reduced))
                tasks.append(('solve', reduced)); continue
            b = self.bipartite(mask) if split else None
            if b is not None:
                if diagnostic: self.record_static('bipartite',count(b),count(mask)-count(b))
                results.append(b); continue
            LOG.info('Exact core: %d vertices; backend=%s', count(mask),self.backend)
            if self.backend == 'highs':
                from independent_ru.milp_solver import solve_core
                results.append(solve_core(self.adj,mask,self.deadline,self.check))
            else:
                if diagnostic: self.set_bound_context(tasks, results)
                results.append(self.search(mask))
        if len(results) != 1: raise RuntimeError('Invalid exact search result stack')
        self.check()
        return results[0]


def exact_cover(graph, timeout_ms=None, use_components=True, tie_break='rid', tie_seed=45, backend='bitset', reporter=None):
    start = time.monotonic()
    # Reorder bit positions for deterministic / seeded search, including reductions.
    vertices = sorted(graph.adj)
    if tie_break == 'random': random.Random(tie_seed).shuffle(vertices)
    # Keep original bit positions for cheap conversion in the common deterministic
    # case. Random mode relabels with byte-independent integer masks.
    if backend == 'bitset_optimized' and graph.n_edges <= 4000000:
        vertices.sort(key=lambda v: -count(graph.adj[v]))
    if tie_break == 'random' or (backend == 'bitset_optimized' and graph.n_edges <= 4000000):
        mapping = {v:i for i,v in enumerate(vertices)}
        if backend == 'bitset_optimized':
            adj = {}
            width = (len(vertices)+7)//8
            for i,v in enumerate(vertices):
                if timeout_ms is not None and time.monotonic() >= start+timeout_ms/1000.0:
                    raise TimeoutError('Deadline during optimized vertex ordering')
                row = bytearray(width)
                for u in bits(graph.adj[v]):
                    j = mapping[u]; row[j//8] |= 1 << (j%8)
                adj[i] = int.from_bytes(row,'little')
        else:
            adj = {mapping[v]: sum(1 << mapping[u] for u in bits(graph.adj[v])) for v in vertices}
        decode = dict(enumerate(vertices))
    else:
        adj = graph.adj; decode = None
    mask = sum(1 << v for v in adj)
    if backend == 'bitset_native':
        from independent_ru.native_solver import NativeMIS
        engine = NativeMIS(adj, 'rid', tie_seed, timeout_ms, backend, reporter)
    elif backend == 'bitset_optimized':
        from independent_ru.optimized_solver import OptimizedMIS
        engine = OptimizedMIS(adj, 'rid', tie_seed, timeout_ms, backend)
        engine.reporter = reporter
        degrees = [count(a) for a in adj.values()]
        sizes = sorted((count(c) for c in components(adj,mask)),reverse=True)
        LOG.info('Optimized graph: vertices=%d edges=%d degree min/mean/max=%d/%.2f/%d components=%d largest=%s',
                 len(adj),graph.n_edges,min(degrees,default=0),sum(degrees)/max(1,len(degrees)),max(degrees,default=0),len(sizes),sizes[:10])
    else:
        engine = ExactMIS(adj, 'rid', tie_seed, timeout_ms, backend)
    if timeout_ms is not None: engine.deadline = start + timeout_ms/1000.0
    try:
        retained = engine.solve(mask, split=use_components)
    finally:
        if backend in ('bitset_optimized','bitset_native'):
            LOG.info('Optimized static reductions: %s; decompositions=%s; dynamic calls=%d kept=%d excluded=%d',
                     engine.static_counts,engine.static_splits,engine.dynamic_calls,engine.dynamic_kept,engine.dynamic_excluded)
    deleted = set(bits(mask & ~retained))
    LOG.info('Exact optimum certified: deleted=%d, search_nodes=%d, %.2fs', len(deleted), engine.nodes, time.monotonic()-start)
    return {decode[v] for v in deleted} if decode is not None else deleted
