"""Opt-in exact branch-and-reduce backend; original bitset backend is unchanged."""
import heapq
import logging
import random
import time

from independent_ru.fast_solver import ExactMIS, bits, count, components

LOG = logging.getLogger('dc_independent_ru')


class OptimizedMIS(ExactMIS):
    def __init__(self, adj, tie_break, seed, timeout_ms, backend='bitset_optimized'):
        super().__init__(adj, tie_break, seed, timeout_ms, backend)
        self.rng = random.Random(seed)
        self.dynamic_calls = self.dynamic_kept = self.dynamic_excluded = 0
        self.dynamic_seconds = self.color_seconds = self.heuristic_seconds = 0.0
        self.last_report = time.monotonic()
        self.static_counts = {}
        self.static_splits = {'components':0,'complement':0}
        self.bound_tasks = []; self.bound_results = []; self.reporter = None

    def record_static(self, name, kept, excluded):
        a,b = self.static_counts.get(name,(0,0))
        self.static_counts[name]=(a+kept,b+excluded)

    def set_bound_context(self, tasks, results):
        self.bound_tasks = list(tasks)
        self.bound_results = [(count(x),count(x)) for x in results]

    def global_bounds(self, lower, upper):
        # Simulate the pending decomposition operations using safe intervals.
        # Unsolved sibling subproblems have trivial [0, |V|] bounds.
        vals = self.bound_results + [(lower,upper)]
        for op,x in reversed(self.bound_tasks):
            if op == 'solve': vals.append((0,count(x)))
            elif op == 'add':
                a,b=vals[-1]; k=count(x); vals[-1]=(a+k,b+k)
            else:
                part=vals[-x:]; del vals[-x:]
                fun=sum if op=='sum' else max
                vals.append((fun(a for a,b in part),fun(b for a,b in part)))
        if len(vals)!=1: raise RuntimeError('Invalid diagnostic decomposition stack')
        return vals[0]

    def adaptive_greedy(self, mask, randomized=False):
        """Adaptive min-degree with lazy heap updates; skip excessive edge work."""
        degrees = {v: count(self.adj[v] & mask) for v in bits(mask)}
        if sum(degrees.values()) > 4000000:
            order = sorted(degrees, key=lambda v: (degrees[v], self.rng.random() if randomized else self.rank[v]))
            kept = 0
            for v in order:
                if mask & (1 << v):
                    kept |= 1 << v; mask &= ~((1 << v) | self.adj[v])
            return kept
        ranks = {v: self.rng.random() if randomized else self.rank[v] for v in degrees}
        heap = [(d, ranks[v], v) for v, d in degrees.items()]
        heapq.heapify(heap); kept = 0
        while mask:
            self.check()
            d, _, v = heapq.heappop(heap); b = 1 << v
            if not mask & b or d != degrees[v]: continue
            gone = mask & (b | self.adj[v]); mask &= ~gone; kept |= b
            for u in bits(gone):
                for w in bits(self.adj[u] & mask):
                    degrees[w] -= 1
                    heapq.heappush(heap, (degrees[w], ranks[w], w))
        return kept

    def local_improve(self, mask, kept):
        """Bounded one-for-two exchange, plus maximal completion."""
        for _ in range(3):
            self.check(); buckets = {}; free = mask & ~kept
            for i, v in enumerate(bits(free)):
                if i % 512 == 0: self.check()
                blockers = self.adj[v] & kept
                if not blockers:
                    kept |= 1 << v
                elif blockers & (blockers-1) == 0:
                    buckets.setdefault(blockers, []).append(v)
            changed = False
            for old, vs in buckets.items():
                if not old & kept: continue
                # Previous exchanges may invalidate candidates; recheck against live set.
                eligible = [v for v in vs if not (kept & (1 << v)) and self.adj[v] & kept == old]
                avail = sum(1 << v for v in eligible)
                for v in eligible:
                    partners = avail & ~((1 << v) | self.adj[v])
                    if partners:
                        kept = (kept & ~old) | (1 << v) | (partners & -partners)
                        changed = True; break
            if not changed: break
        for v in bits(mask & ~kept):
            if not self.adj[v] & kept: kept |= 1 << v
        return kept

    def initial(self, mask):
        start = time.monotonic()
        best = self.greedy(mask)
        for randomized in (False, True, True):
            self.check()
            trial = self.local_improve(mask, self.adaptive_greedy(mask, randomized))
            if count(trial) > count(best): best = trial
        self.heuristic_seconds += time.monotonic()-start
        return best

    def reduce_branch(self, mask):
        """Safe residual reductions with bounded work; no approximation."""
        start = time.monotonic(); before = count(mask); retained = 0
        self.dynamic_calls += 1
        # Two passes suffice for a cheap reduction; missing reductions is safe.
        for _ in range(2):
            old = mask
            for i, v in enumerate(bits(mask)):
                if i % 256 == 0: self.check()
                b = 1 << v
                if not mask & b: continue
                neigh = self.adj[v] & mask; d = count(neigh)
                if d <= 1 or (d <= 12 and all(not (neigh & ~(self.adj[u] | (1 << u))) for u in bits(neigh))):
                    retained |= b; mask &= ~(b | neigh)
            if mask == old: break
        # Cheap closed-neighborhood domination, limited to 2048 comparisons.
        checks = 0
        for v in bits(mask):
            b = 1 << v
            if not mask & b: continue
            closed = (self.adj[v] | b) & mask
            for u in bits(closed & ~b):
                if mask & (1 << u) and not closed & ~(self.adj[u] | (1 << u)):
                    mask &= ~(1 << u)
                checks += 1
                if checks >= 2048: break
            if checks >= 2048: break
        self.dynamic_kept += count(retained)
        self.dynamic_excluded += before-count(mask)-count(retained)
        self.dynamic_seconds += time.monotonic()-start
        return mask, retained

    def color(self, mask):
        """Clique cover, choosing among a few candidates by residual degree.

        Every emitted color class is a conflict clique. Prefix bounds remain
        valid even when ordering within a class changes.
        """
        start = time.monotonic(); order = []; bounds = []; remaining = mask; k = 0
        lookahead = 4 if count(mask) <= 512 else 1
        while remaining:
            if k % 128 == 0: self.check()
            k += 1; avail = remaining; group = []
            while avail:
                sample = []; tmp = avail
                for _ in range(lookahead):
                    if not tmp: break
                    b = tmp & -tmp; tmp ^= b; sample.append(b.bit_length()-1)
                v = max(sample, key=lambda u: count(self.adj[u] & avail)) if len(sample)>1 else sample[0]
                b = 1 << v; group.append(v); remaining ^= b
                avail &= self.adj[v] & remaining
            # Reverse search visits high-degree members first within each clique.
            if len(group)>1:
                group.sort(key=lambda v: count(self.adj[v] & mask))
            order.extend(group); bounds.extend([k]*len(group))
        self.color_seconds += time.monotonic()-start
        return order, bounds

    def search(self, mask):
        start = time.monotonic(); nodes0 = self.nodes
        best = self.initial(mask); best_n = count(best)
        order, bound = self.color(mask)
        root_upper = bound[-1] if bound else 0
        global_lo,global_hi=self.global_bounds(best_n,root_upper)
        LOG.info('Optimized core initial: vertices=%d, MIS lower=%d upper=%d gap=%d; global active MIS lower=%d upper=%d gap=%d', count(mask), best_n, root_upper, root_upper-best_n,global_lo,global_hi,global_hi-global_lo)
        if self.reporter:self.reporter.update_active(global_lo,global_hi,'optimized_initial',force=True)
        stack = [[mask, 0, 0, order, bound, len(order)-1]]
        def report(label, pending_upper=None):
            # Frames are all pending disjoint include branches. During an
            # interrupted child construction the parent branch bound is retained.
            upper = max([best_n] + ([pending_upper] if pending_upper is not None else []) +
                        [f[2]+f[4][f[5]] for f in stack if f[5]>=0])
            elapsed = time.monotonic()-start
            global_lo,global_hi=self.global_bounds(best_n,upper)
            if self.reporter:self.reporter.update_active(global_lo,global_hi,'optimized_'+label,nodes=self.nodes)
            LOG.info('Global active MIS bounds: lower=%d upper=%d gap=%d (isolated nonconflicting tuples excluded)',global_lo,global_hi,global_hi-global_lo)
            try:
                import resource
                LOG.info('Process peak RSS (Linux KiB): %d',resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            except ImportError:
                pass
            LOG.info('Optimized core %s: nodes=%d, MIS lower=%d upper=%d gap=%d, elapsed=%.2fs, nodes/s=%.1f, dynamic_calls=%d kept=%d excluded=%d reduction_s=%.2f coloring_s=%.2f heuristic_s=%.2f',
                     label,self.nodes-nodes0,best_n,upper,upper-best_n,elapsed,(self.nodes-nodes0)/max(elapsed,1e-9),self.dynamic_calls,self.dynamic_kept,self.dynamic_excluded,self.dynamic_seconds,self.color_seconds,self.heuristic_seconds)
        pending_upper = None
        try:
            while stack:
                self.check()
                if time.monotonic()-self.last_report>=30:
                    report('progress'); self.last_report=time.monotonic()
                f = stack[-1]; candidates, chosen, size, order, bound, i = f
                if i<0 or size+bound[i]<=best_n: stack.pop(); continue
                pending_upper = size+bound[i]
                v=order[i]; b=1<<v; f[5]-=1; f[0]&=~b
                if not candidates & b: pending_upper=None; continue
                new=chosen|b; nxt=f[0]&~self.adj[v]; new_n=size+1; self.nodes+=1
                # Adaptive frequency: cheaper small residuals get reductions more often.
                residual=count(nxt)
                if nxt and (self.nodes%64==1 or (residual<=256 and self.nodes%4==1)):
                    nxt, forced=self.reduce_branch(nxt); new|=forced; new_n+=count(forced)
                    # Resolve disconnected trivial components directly; leave
                    # nontrivial components to certified coloring/search.
                    if nxt and residual<=256:
                        for comp in components(self.adj,nxt):
                            resolved=self.bipartite(comp)
                            if resolved is not None:
                                new|=resolved; new_n+=count(resolved); nxt&=~comp
                if new_n>best_n:
                    best,best_n=new,new_n
                    if self.reporter:report('incumbent',pending_upper)
                if nxt and new_n+count(nxt)>best_n:
                    o,c=self.color(nxt)
                    if c and new_n+c[-1]>best_n: stack.append([nxt,new,new_n,o,c,len(o)-1])
                pending_upper=None
        except TimeoutError:
            report('timeout',pending_upper); raise
        report('certified')
        return best
