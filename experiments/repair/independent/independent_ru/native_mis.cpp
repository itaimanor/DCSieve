// Exact cardinality MIS. Conflict cliques provide certified upper bounds.
// C ABI for ctypes; no third-party libraries or Python ABI dependency.
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <numeric>
#include <random>
#include <vector>
#include <stdexcept>
using U=uint64_t; using B=std::vector<U>; using Clock=std::chrono::steady_clock;
using Report=int(*)(int,int,uint64_t,const int*,int,int);
static int pc(U x){
 // Portable inline SWAR avoids a libgcc call on generic x86-64 builds.
 x-=((x>>1)&0x5555555555555555ULL);x=(x&0x3333333333333333ULL)+((x>>2)&0x3333333333333333ULL);
 x=(x+(x>>4))&0x0f0f0f0f0f0f0f0fULL;return int((x*0x0101010101010101ULL)>>56);
} static int tz(U x){return __builtin_ctzll(x);}
static int cnt(const B& b){int n=0; for(U x:b)n+=pc(x);return n;}
static bool has(const B& b,int v){return b[v/64]&(U(1)<<(v%64));}
static void clear(B& b,int v){b[v/64]&=~(U(1)<<(v%64));}
static void set(B& b,int v){b[v/64]|=U(1)<<(v%64);}
static std::vector<int> verts(const B& b){std::vector<int> r; for(size_t i=0;i<b.size();++i)for(U x=b[i];x;x&=x-1)r.push_back(int(i*64+tz(x)));return r;}
struct Stop{};
struct Engine {
 int n,w; std::vector<B> adj; std::vector<int> perm,best; std::mt19937 rng; Report report; uint64_t nodes=0; int upper=0,lastlo=-1,lasthi=-1; Clock::time_point deadline,last; bool timed;
 Engine(int N,const U* data,int seed,double seconds,Report cb):n(N),w((N+63)/64),adj(N,B(w)),perm(N),rng(seed),report(cb),deadline(Clock::now()),last(deadline),timed(seconds>=0){
  if(timed)deadline+=std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(seconds));
  std::iota(perm.begin(),perm.end(),0); std::vector<int>d(n); for(int v=0;v<n;++v)for(int j=0;j<w;++j)d[v]+=pc(data[size_t(v)*w+j]);
  // High conflict degree first for clique-cover construction; reverse order branches on low-degree tuples.
  std::stable_sort(perm.begin(),perm.end(),[&](int a,int b){return d[a]>d[b];});
  std::vector<int> inv(n);for(int i=0;i<n;++i)inv[perm[i]]=i;
  for(int i=0;i<n;++i){for(int j=0;j<w;++j)for(U x=data[size_t(perm[i])*w+j];x;x&=x-1){int v=j*64+tz(x);if(v<n)set(adj[i],inv[v]);} clear(adj[i],i);}
 }
 void check(){if(timed&&Clock::now()>=deadline)throw Stop{};}
#if defined(__x86_64__) && defined(__GNUC__)
 __attribute__((target("popcnt"))) static int degree_hw(const U* a,const U* b,int w){int d=0;for(int j=0;j<w;++j)d+=__builtin_popcountll(a[j]&b[j]);return d;}
#endif
 int deg(int v,const B& p){
#if defined(__x86_64__) && defined(__GNUC__)
  if(__builtin_cpu_supports("popcnt"))return degree_hw(adj[v].data(),p.data(),w);
#endif
  int d=0;for(int j=0;j<w;++j)d+=pc(adj[v][j]&p[j]);return d;
 }
 B full(){B p(w,~U(0));if(n%64)p.back()=(U(1)<<(n%64))-1;return p;}
 void publish(int hi,int stage,bool force=false){
  upper=std::max(int(best.size()),hi); auto now=Clock::now();
  if(force||lastlo!=int(best.size())||lasthi!=upper||now-last>=std::chrono::seconds(30)){
   std::vector<int> original;for(int v:best)original.push_back(perm[v]);
   if(report&&report(int(best.size()),upper,nodes,original.data(),int(original.size()),stage))throw Stop{};
   last=now;lastlo=int(best.size());lasthi=upper;
  }
 }
 void improve(const std::vector<int>& s){if(s.size()>best.size())best=s;}
 std::vector<int> greedy(B p,bool randomized){
  std::vector<int> out;
  while(true){check();auto vs=verts(p);if(vs.empty())break;
   int v=-1,m=n+1; std::vector<std::pair<int,int>> ranked; if(randomized)ranked.reserve(vs.size());
   for(int u:vs){int d=deg(u,p);if(d<m){m=d;v=u;}if(randomized)ranked.emplace_back(d,u);}
   if(randomized){size_t k=std::min<size_t>(8,ranked.size());std::partial_sort(ranked.begin(),ranked.begin()+k,ranked.end());v=ranked[rng()%k].second;}
   out.push_back(v);clear(p,v);for(int j=0;j<w;++j)p[j]&=~adj[v][j];
  }return out;
 }
 // Local 1->2 exchanges, then maximal completion. Recompute blockers after every exchange.
 void local(std::vector<int>& s,const B& domain){
  B kept(w);for(int v:s)set(kept,v);
  for(int pass=0;pass<8;++pass){check();std::vector<std::vector<int>> buckets(n);bool changed=false;
   for(int v:verts(domain))if(!has(kept,v)){int k=0,u=-1;for(int j=0;j<w&&k<2;++j){U x=adj[v][j]&kept[j];if(x){k+=pc(x);u=j*64+tz(x);}}
    if(k==0){set(kept,v);changed=true;}else if(k==1)buckets[u].push_back(v);}
   for(int u:s)if(has(kept,u)){
    B eligible(w);for(int v:buckets[u])if(!has(kept,v)&&deg(v,kept)==1&&has(adj[v],u))set(eligible,v);
    bool done=false;for(int v:verts(eligible)){for(int j=0;j<w;++j){U x=eligible[j]&~adj[v][j];if(j==v/64)x&=~(U(1)<<(v%64));if(x){clear(kept,u);set(kept,v);set(kept,j*64+tz(x));changed=done=true;break;}}if(done)break;}
   }s=verts(kept);if(!changed)break;
  }
 }
 struct Frame{B p;std::vector<int> order,colors;int i,base;};
 // Each group is a clique of conflicts, hence an upper bound of one retained tuple.
 // Root tries multiple vertex orders; branches use a fast bit-parallel cover.
 Frame color(B p,int base,int mode=0){
  Frame f{p,{}, {},-1,base};B rem=p;int k=0;
  auto pick=[&](const B& a,int first,int end){if(mode>=2){int bestv=-1,bestd=-1,seen=0;for(int j=first;j<=end&&seen<8;++j)for(U x=a[j];x&&seen<8;x&=x-1,++seen){int v=j*64+tz(x),d=deg(v,a);if(d>bestd){bestd=d;bestv=v;}}return bestv;}if(mode==1){for(int j=end;j>=first;--j)if(a[j])return j*64+63-__builtin_clzll(a[j]);}else{for(int j=first;j<=end;++j)if(a[j])return j*64+tz(a[j]);}return -1;};
  int first=0,end=w-1;
  while(first<=end){while(first<=end&&!rem[first])++first;while(end>=first&&!rem[end])--end;if(first>end)break;
   if((++k&127)==0)check(); B avail=rem;
   int lo=first,hi=end;
   while(lo<=hi){int v=pick(avail,lo,hi);if(v<0)break;f.order.push_back(v);f.colors.push_back(k);clear(rem,v);
    for(int j=lo;j<=hi;++j)avail[j]&=adj[v][j]&rem[j];while(lo<=hi&&!avail[lo])++lo;while(hi>=lo&&!avail[hi])--hi;
   }
  } f.i=int(f.order.size())-1;return f;
 }
 // Improve a valid root clique partition by relocating vertices from small
 // classes. A move is legal only if the destination is a conflict clique
 // including the moved vertex. Failed group evacuations are rolled back.
 Frame compact(Frame f){
  int k=f.colors.empty()?0:f.colors.back();std::vector<std::vector<int>> groups(k);
  for(size_t i=0;i<f.order.size();++i)groups[f.colors[i]-1].push_back(f.order[i]);
  for(int pass=0;pass<3;++pass){check();bool improved=false;
   std::vector<int> ids(k);std::iota(ids.begin(),ids.end(),0);
   std::stable_sort(ids.begin(),ids.end(),[&](int a,int b){return groups[a].size()<groups[b].size();});
   for(int g:ids){if(groups[g].empty()||groups[g].size()>12)continue;check();
    std::vector<int> moved;bool ok=true;
    for(int v:groups[g]){int dest=-1;
     for(auto it=ids.rbegin();it!=ids.rend();++it){int j=*it;if(j==g||groups[j].empty())continue;
      bool fits=true;for(int u:groups[j])if(!has(adj[v],u)){fits=false;break;}
      if(fits){dest=j;break;}
     }
     if(dest<0){ok=false;break;}groups[dest].push_back(v);moved.push_back(dest);
    }
    if(ok){groups[g].clear();improved=true;}else for(auto it=moved.rbegin();it!=moved.rend();++it)groups[*it].pop_back();
   }
   if(!improved)break;
  }
  f.order.clear();f.colors.clear();k=0;
  for(const auto& g:groups)if(!g.empty()){++k;for(int v:g){f.order.push_back(v);f.colors.push_back(k);}}
  f.i=int(f.order.size())-1;return f;
 }
 void verify_partition(const Frame& f){
  B seen(w),group(w);int previous=0;
  if(f.order.size()!=f.colors.size()||int(f.order.size())!=cnt(f.p))throw std::runtime_error("Invalid clique partition size");
  for(size_t i=0;i<f.order.size();++i){int v=f.order[i],c=f.colors[i];
   if(v<0||v>=n||has(seen,v)||!has(f.p,v)||c<previous||c>previous+1||c<1)throw std::runtime_error("Invalid clique partition order");
   if(c!=previous){std::fill(group.begin(),group.end(),0);previous=c;}
   for(int j=0;j<w;++j)if(group[j]&~adj[v][j])throw std::runtime_error("Invalid conflict clique");
   set(group,v);set(seen,v);
  }
 }
 int ub(const Frame& f){return f.i<0?f.base:f.base+f.colors[f.i];}
 int solve(){
  if(!n){publish(0,3,true);return 0;} B p=full(); upper=n; // initial feasible singleton
  best={n-1};publish(n,0,true);
  auto root=color(p,0);verify_partition(root);publish(ub(root),1,true);auto alt=color(p,0,1);verify_partition(alt);if(ub(alt)<ub(root))root=std::move(alt);publish(ub(root),1,true);auto look=color(p,0,2);verify_partition(look);if(ub(look)<ub(root))root=std::move(look);publish(ub(root),1,true);root=compact(std::move(root));verify_partition(root);publish(ub(root),1,true);
  // Root initialization has bounded restarts and immediately publishes each improvement.
  for(int i=0;i<10&&int(best.size())<upper;++i){auto s=greedy(p,i!=0);local(s,p);improve(s);publish(upper,1);}
  if(int(best.size())==upper){publish(upper,3,true);return 0;}
  std::vector<Frame> stack;stack.push_back(std::move(root));std::vector<int> chosen;
  auto global=[&](){int u=int(best.size());for(const auto& f:stack)u=std::max(u,ub(f));return std::min(u,upper);};
  while(!stack.empty()){
   check(); Frame& f=stack.back();chosen.resize(f.base);
   if(f.i<0||ub(f)<=int(best.size())){stack.pop_back();publish(global(),2);continue;}
   int v=f.order[f.i--];clear(f.p,v);chosen.push_back(v);++nodes; B q(w);int total=0;
   for(int j=0;j<w;++j){q[j]=f.p[j]&~adj[v][j];total+=pc(q[j]);}
   // Cheap exact leaf/simplicial reductions only on small residuals, to avoid slowing every node.
   if(total<=256 && total>0 && (nodes&15)==1){
    for(int u:verts(q))if(has(q,u)){
     int d=deg(u,q);if(d<=1){chosen.push_back(u);clear(q,u);for(int j=0;j<w;++j)q[j]&=~adj[u][j];}
    }total=cnt(q);
   }
   if(chosen.size()>best.size()){improve(chosen);/* parent branch still active until its child bound is computed */publish(upper,2);}
   // Reuse the parent's coloring bound on the induced child before recoloring.
   if(int(chosen.size())+total>int(best.size())){
    int old=-1,classes=0;for(int i=0;i<=f.i;++i)if(has(q,f.order[i])&&f.colors[i]!=old){old=f.colors[i];++classes;}
    if(int(chosen.size())+classes>int(best.size())){
     auto child=color(std::move(q),int(chosen.size()));
     if(ub(child)>int(best.size()))stack.push_back(std::move(child));
    }
   }
   // Upper bound is evaluated only after a branch has been fully accounted for.
   if((nodes&255)==0||Clock::now()-last>=std::chrono::seconds(30))publish(global(),2);
  }
  publish(int(best.size()),3,true);return 0;
 }
};
extern "C" int independent_mis(int n,const U* rows,int seed,double seconds,Report cb,int* solution,int* size){
 try{Engine e(n,rows,seed,seconds,cb);try{e.solve();}catch(const Stop&){try{e.publish(e.upper,4,true);}catch(const Stop&){}return 1;}*size=int(e.best.size());for(int i=0;i<*size;++i)solution[i]=e.perm[e.best[i]];return 0;}catch(...){return 2;}
}
