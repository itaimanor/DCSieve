"""Exact Min-Ones-SAT via PySAT RC2. One hard clause per conflict,
one unit soft clause per active tuple. No secondary repair objective."""
import logging
import multiprocessing as mp
import random
import time
import traceback
from independent_ru.fast_solver import bits, components

LOG = logging.getLogger('dc_independent_ru')


def _solve(adj, tie_break, seed, use_components, reporter=None):
    try:
        from pysat.formula import WCNF
        from pysat.examples.rc2 import RC2
    except ImportError as e:
        raise RuntimeError('RC2 requires python-sat in the repair Python environment') from e
    mask = sum(1<<v for v in adj)
    deleted = set(); solved_vertices=0; active=len(adj)
    for comp in (components(adj,mask) if use_components else [mask]):
        vertices = list(bits(comp))
        if not vertices: continue
        if tie_break == 'random': random.Random(seed).shuffle(vertices)
        mapping = {v:i+1 for i,v in enumerate(vertices)}
        formula = WCNF(); start=time.monotonic()
        for u in vertices:
            for v in bits(adj[u] & comp & ~((1<<(u+1))-1)):
                formula.append([mapping[u],mapping[v]])
            formula.append([-mapping[u]],weight=1)
        LOG.info('RC2 model: variables=%d hard=%d soft=%d build_s=%.2f',len(vertices),len(formula.hard),len(formula.soft),time.monotonic()-start)
        # Each processed unsatisfiable core raises a certified lower bound on
        # the component's deletion objective. Other components contribute at
        # least zero deletions; solved components contribute their exact cost.
        class ReportingRC2(RC2):
            def process_core(self,*args,**kwargs):
                result=super().process_core(*args,**kwargs)
                if reporter:
                    reporter.update_active(solved_vertices-len(deleted),active-len(deleted)-int(self.cost),'rc2_core')
                return result
        with ReportingRC2(formula, solver='g3') as solver:
            model = solver.compute()
            if model is None: raise RuntimeError('RC2 did not return a certified optimum')
            positive = set(x for x in model if 0<x<=len(vertices))
            selected = {v for v in vertices if mapping[v] in positive}
            if len(selected)!=solver.cost:
                raise RuntimeError('RC2 soft-cost/cardinality mismatch')
            LOG.info('RC2 optimum certified: deleted=%d elapsed_s=%.2f',len(selected),time.monotonic()-start)
            deleted.update(selected);solved_vertices+=len(vertices)
            if reporter:reporter.update_active(solved_vertices-len(deleted),active-len(deleted),'rc2_component_optimal',force=True)
    return deleted


def _child(conn, adj, tie_break, seed, use_components, reporter=None):
    logging.basicConfig(level=logging.INFO,format='%(asctime)s [%(levelname)s] %(message)s')
    try:
        conn.send(('ok', _solve(adj,tie_break,seed,use_components,reporter)))
    except BaseException:
        conn.send(('error',traceback.format_exc()))
    finally:
        conn.close()


def exact_rc2_cover(graph, timeout_ms=None, tie_break='rid', tie_seed=45, use_components=True, reporter=None):
    if not graph.n_edges: return set()
    if timeout_ms is None: return _solve(graph.adj,tie_break,tie_seed,use_components,reporter)
    # A separate process gives a hard deadline even during native SAT search
    # or formula construction. Spawn is compatible with Windows and Linux.
    deadline = time.monotonic()+timeout_ms/1000.0
    ctx=mp.get_context('spawn'); recv,send=ctx.Pipe(duplex=False)
    proc=ctx.Process(target=_child,args=(send,graph.adj,tie_break,tie_seed,use_components,reporter))
    try:
        proc.start(); send.close()
        if not recv.poll(max(0,deadline-time.monotonic())):
            raise TimeoutError('RC2 exceeded solver deadline; no optimum certified')
        try: status,value=recv.recv()
        except EOFError: raise RuntimeError('RC2 worker exited without a certified result')
        if time.monotonic()>=deadline: raise TimeoutError('RC2 exceeded solver deadline; no optimum certified')
        if status!='ok': raise RuntimeError('RC2 worker failed:\n'+value)
        return value
    finally:
        send.close(); recv.close()
        if proc.pid is not None:
            proc.join(0.2)
            if proc.is_alive(): proc.terminate(); proc.join(2)
            if proc.is_alive(): proc.kill(); proc.join()
