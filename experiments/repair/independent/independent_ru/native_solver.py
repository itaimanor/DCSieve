"""Native exact core with Python reduction/decomposition and durable callbacks."""
import ctypes
import hashlib
import logging
import os
import subprocess
import tempfile
import time
from independent_ru.fast_solver import bits, count
from independent_ru.optimized_solver import OptimizedMIS
LOG=logging.getLogger('dc_independent_ru')


def load_native():
    source=os.path.join(os.path.dirname(__file__),'native_mis.cpp')
    with open(source,'rb') as f: digest=hashlib.sha256(f.read()).hexdigest()[:16]
    # The cache is next to the installed source; no HOME or system temp dependency.
    target=os.path.join(os.path.dirname(source),'native_mis_'+digest+'.so')
    if not os.path.isfile(target):
        fd,tmp=tempfile.mkstemp(prefix='.native_mis_',suffix='.so',dir=os.path.dirname(source)); os.close(fd)
        try:
            subprocess.check_call([os.environ.get('CXX','g++'),'-O3','-std=c++14','-DNDEBUG','-shared','-fPIC',source,'-o',tmp])
            os.replace(tmp,target)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    lib=ctypes.CDLL(target)
    callback=ctypes.CFUNCTYPE(ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_uint64,ctypes.POINTER(ctypes.c_int),ctypes.c_int,ctypes.c_int)
    lib.independent_mis.argtypes=[ctypes.c_int,ctypes.POINTER(ctypes.c_uint64),ctypes.c_int,ctypes.c_double,callback,ctypes.POINTER(ctypes.c_int),ctypes.POINTER(ctypes.c_int)]
    lib.independent_mis.restype=ctypes.c_int
    return lib,callback


class NativeMIS(OptimizedMIS):
    def __init__(self,adj,tie_break,seed,timeout_ms,backend='bitset_optimized',reporter=None):
        super().__init__(adj,tie_break,seed,timeout_ms,backend)
        self.seed=seed;self.reporter=reporter

    def search(self,mask):
        import numpy as np
        start=time.monotonic(); vertices=list(bits(mask)); n=len(vertices); w=(n+63)//64
        # Vectorized extraction/repacking; avoids Python loops over millions of edges.
        width=(max(self.adj,default=0)+8)//8
        matrix=np.zeros((n,w*8),dtype=np.uint8)
        ix=np.asarray(vertices,dtype=np.int64)
        for i,v in enumerate(vertices):
            if i%256==0:self.check()
            row=np.frombuffer(self.adj[v].to_bytes(width,'little'),dtype=np.uint8)
            selected=(row[ix//8]>>(ix%8))&1
            packed=np.packbits(selected.astype(np.uint8),bitorder='little')
            matrix[i,:len(packed)]=packed
        lib,cbtype=load_native(); errors=[]; last_nodes=[0]; out=(ctypes.c_int*n)(); size=ctypes.c_int()
        def cb(lo,hi,nodes,ptr,length,stage):
            try:
                last_nodes[0]=int(nodes)
                a,b=self.global_bounds(lo,hi)
                # Verify the native incumbent before accepting its lower bound.
                kept=sum(1<<vertices[ptr[i]] for i in range(length))
                if count(kept)!=lo or any(self.adj[v]&kept for v in bits(kept)):raise RuntimeError('Invalid native incumbent')
                LOG.info('Native core: MIS %d..%d; global active MIS %d..%d; nodes=%d; stage=%d; %.2fs',lo,hi,a,b,nodes,stage,time.monotonic()-start)
                if self.reporter:self.reporter.update_active(a,b,'native_core',nodes=self.nodes+int(nodes),force=(stage==4))
                return 0
            except BaseException as exc:errors.append(exc);return 1
        callback=cbtype(cb)
        self.check(); remaining=-1.0 if self.deadline is None else max(0.0,self.deadline-time.monotonic())
        rc=lib.independent_mis(n,matrix.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),int(self.seed)%2147483647,remaining,callback,out,ctypes.byref(size))
        self.nodes+=last_nodes[0]
        if errors:raise errors[0]
        if rc==1:raise TimeoutError('Native exact solver deadline; no optimum certified')
        if rc!=0:raise RuntimeError('Native exact solver failed (code {})'.format(rc))
        kept=sum(1<<vertices[out[i]] for i in range(size.value))
        if count(kept)!=size.value or any(self.adj[v]&kept for v in bits(kept)):raise RuntimeError('Invalid native solution')
        return kept
