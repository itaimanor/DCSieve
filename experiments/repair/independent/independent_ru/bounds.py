"""Persist whole-dataset certified bounds independently of successful repair output."""
import json
import errno
import logging
import os
import tempfile
import time
from independent_ru.fast_solver import bits, count, ExactMIS
LOG=logging.getLogger('dc_independent_ru')

class BoundsReporter:
    def __init__(self,path,graph,backend,total,started=None,fingerprint=None):
        self.path=path;self.total=total;self.active=len(graph.adj);self.isolated=total-self.active
        if self.isolated<0:raise ValueError('Invalid graph size')
        self.backend=backend;self.fingerprint=fingerprint;self.edges=graph.n_edges
        self.started=time.monotonic() if started is None else started
        self.lo=self.isolated;self.hi=total;self.last=None;self.last_nodes=None
        self.update(self.lo,self.hi,'graph_ready',force=True)

    def update_active(self,lo,hi,stage,**kw):
        self.update(lo+self.isolated,hi+self.isolated,stage,**kw)

    def update(self,lo,hi,stage,force=False,nodes=None,status='in_progress'):
        lo,hi=int(lo),int(hi)
        if not 0<=lo<=hi<=self.total:raise RuntimeError('Invalid certified bound interval')
        newlo,newhi=max(lo,self.lo),min(hi,self.hi)
        if newlo>newhi:raise RuntimeError('Inconsistent certified bounds: {}..{} and {}..{}'.format(self.lo,self.hi,lo,hi))
        changed=(newlo,newhi)!=(self.lo,self.hi)
        self.lo,self.hi=newlo,newhi
        if nodes is not None:self.last_nodes=nodes
        now=time.monotonic()
        if not (force or changed or self.last is None or now-self.last>=30):return
        obj={'schema_version':1,'backend':self.backend,'graph_sha256':self.fingerprint,'n_tuples':self.total,'n_active_vertices':self.active,'n_isolated_vertices':self.isolated,'n_conflict_edges':self.edges,'mis_lower_bound':self.lo,'mis_upper_bound':self.hi,'deletion_lower_bound':self.total-self.hi,'deletion_upper_bound':self.total-self.lo,'absolute_gap':self.hi-self.lo,'optimum_cardinality_certified':self.lo==self.hi,'repair_completed':status=='exact_completed','status':status,'stage':stage,'elapsed_solver_seconds':round(now-self.started,6),'timestamp_unix':time.time(),'search_nodes':self.last_nodes}
        if self.path:
            parent=os.path.dirname(os.path.abspath(self.path));os.makedirs(parent,exist_ok=True)
            fd,tmp=tempfile.mkstemp(prefix='.bounds_',suffix='.tmp',dir=parent)
            try:
                with os.fdopen(fd,'w',encoding='utf-8') as f:
                    json.dump(obj,f,sort_keys=True,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
                os.replace(tmp,self.path)
                # Also persist the directory entry (Linux). Atomic replace preserves old snapshot if killed mid-write.
                if hasattr(os,'O_DIRECTORY'):
                    dfd=os.open(parent,os.O_DIRECTORY|os.O_RDONLY)
                    try:
                        try:os.fsync(dfd)
                        except OSError as exc:
                            if exc.errno not in (errno.EINVAL,errno.ENOTSUP,errno.EBADF):raise
                            LOG.warning('Directory fsync is unsupported; snapshot file itself was fsynced')
                    finally:os.close(dfd)
            finally:
                if os.path.exists(tmp):os.unlink(tmp)
            with open(os.path.splitext(self.path)[0]+'_history.jsonl','a',encoding='utf-8') as f:
                f.write(json.dumps(obj,sort_keys=True)+'\n');f.flush();os.fsync(f.fileno())
        LOG.info('Certified whole-dataset bounds: MIS=%d..%d deletions=%d..%d gap=%d stage=%s status=%s',self.lo,self.hi,self.total-self.hi,self.total-self.lo,self.hi-self.lo,stage,status)
        self.last=now

    def refresh(self):
        # A spawned RC2 worker can have improved the on-disk interval. Merge
        # after it exits and before writing a terminal status in the parent.
        if not self.path or not os.path.isfile(self.path):return
        with open(self.path,encoding='utf-8') as f:obj=json.load(f)
        if obj.get('graph_sha256')!=self.fingerprint or obj.get('backend')!=self.backend or obj.get('n_tuples')!=self.total:
            raise RuntimeError('Mismatched bound snapshot')
        lo=max(self.lo,int(obj['mis_lower_bound']));hi=min(self.hi,int(obj['mis_upper_bound']))
        if not 0<=lo<=hi<=self.total:raise RuntimeError('Inconsistent persisted bounds')
        self.lo,self.hi=lo,hi
        if obj.get('search_nodes') is not None:self.last_nodes=max(self.last_nodes or 0,obj['search_nodes'])

    def initialize(self,graph,deadline=None):
        # A feasible independent set and a partition into conflict cliques.
        # No solver-specific assumption; applies also to RC2, Z3, and HiGHS.
        engine=ExactMIS(graph.adj,'rid',45,None);engine.deadline=deadline
        mask=sum(1<<v for v in graph.adj)
        if not mask:self.update_active(0,0,'empty_graph',force=True);return
        engine.check();kept=engine.greedy(mask)
        if any(graph.adj[v]&kept for v in bits(kept)):raise RuntimeError('Invalid initial independent set')
        self.update_active(count(kept),self.active,'initial_feasible',force=True)
        engine.check();order,bound=engine.color(mask)
        self.update_active(count(kept),bound[-1],'initial_clique_cover',force=True)
