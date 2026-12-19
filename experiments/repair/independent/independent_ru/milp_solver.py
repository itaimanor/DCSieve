"""Optional native HiGHS MILP solver for irreducible exact MIS cores.
Requires SciPy >= 1.9 (not included in legacy Python 3.7 environment).
"""
from array import array
import logging
import math
import time

from independent_ru.fast_solver import bits, count
LOG = logging.getLogger('dc_independent_ru')


def edge_cliques(adj, mask, check=lambda: None):
    """Cover all conflict edges by cliques; each clique induces sum x <= 1.

    Pending contains only still-uncovered forward edges. Removing an edge
    requires a previously emitted clique that contains both endpoints.
    """
    pending = {u:adj[u] & mask & ~((1 << (u+1))-1) for u in bits(mask)}
    for u in bits(mask):
        while pending[u]:
            check()
            clique = [u]; chosen = 1 << u; available = pending[u]
            while available:
                b = available & -available; v = b.bit_length()-1
                clique.append(v); chosen |= b
                available &= adj[v] & ~chosen
            for v in clique:
                pending[v] &= ~chosen
            yield clique


def solve_core(adj, mask, deadline, check):
    try:
        import numpy as np
        from scipy.sparse import csr_matrix
        from scipy.optimize import milp, Bounds, LinearConstraint
    except ImportError as e:
        raise RuntimeError('HiGHS backend requires scipy>=1.9 in a supported Python environment') from e
    start = time.monotonic(); vertices = list(bits(mask)); mapping = {v:i for i,v in enumerate(vertices)}
    indices = array('i'); indptr = array('i',[0]); n = len(vertices)
    for clique in edge_cliques(adj,mask,check):
        indices.extend(mapping[v] for v in clique)
        if len(indices)>25000000:
            raise RuntimeError('HiGHS clique model exceeded 25 million nonzeros; use bitset or a larger dedicated solver')
        indptr.append(len(indices))
    m = len(indptr)-1
    mat = csr_matrix((np.ones(len(indices)),np.asarray(indices,dtype=np.int32),np.asarray(indptr,dtype=np.int32)),shape=(m,n))
    LOG.info('HiGHS model: %d binary variables, %d clique rows, %d nonzeros, built in %.2fs',n,m,len(indices),time.monotonic()-start)
    check(); options = {'mip_rel_gap':0.0}
    if deadline is not None: options['time_limit']=max(0.001,deadline-time.monotonic())
    result = milp(c=-np.ones(n),integrality=np.ones(n),bounds=Bounds(0,1),constraints=LinearConstraint(mat,-np.inf,1),options=options)
    LOG.info('HiGHS result: status=%s, objective=%s, dual_bound=%s, gap=%s',result.status,result.fun,getattr(result,'mip_dual_bound',None),getattr(result,'mip_gap',None))
    if result.status != 0 or result.x is None:
        raise RuntimeError('HiGHS did not certify an exact repair: {}'.format(result.message))
    rounded = np.rint(result.x)
    if np.any(np.abs(result.x-rounded)>1e-6) or np.any((rounded<0)|(rounded>1)):
        raise RuntimeError('HiGHS solution failed binary integrality check')
    kept = sum(1<<v for v,x in zip(vertices,rounded) if x==1)
    if any(adj[v] & kept for v in bits(kept)):
        raise RuntimeError('HiGHS solution violates a conflict edge')
    bound = getattr(result,'mip_dual_bound',None)
    if bound is None or not math.isfinite(bound) or math.ceil(bound-1e-6) < -count(kept):
        raise RuntimeError('HiGHS integer objective bound did not certify cardinality optimality')
    check()
    return kept
