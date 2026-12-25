"""Independent mesh audit; reads OpenSCAD ASCII STL, not candidate calculator."""
import collections, math, re
from pathlib import Path

def meshes(path):
    verts=[tuple(round(float(k),5) for k in v) for v in re.findall(r'vertex\s+([-+\deE.]+)\s+([-+\deE.]+)\s+([-+\deE.]+)',Path(path).read_text())]
    if not verts or len(verts)%3: raise ValueError("invalid ASCII STL")
    faces=[tuple(verts[i:i+3]) for i in range(0,len(verts),3)]
    edges=collections.defaultdict(list)
    for i,f in enumerate(faces):
        if len(set(f))!=3: raise ValueError("degenerate triangle")
        for a,b in zip(f,f[1:]+f[:1]): edges[tuple(sorted((a,b)))].append(i)
    if any(len(v)!=2 for v in edges.values()): raise ValueError("non-watertight edge")
    adj=collections.defaultdict(set)
    for a,b in edges.values(): adj[a].add(b);adj[b].add(a)
    unseen=set(range(len(faces))); groups=[]
    while unseen:
        stack=[unseen.pop()]; g=[]
        while stack:
            i=stack.pop();g.append(faces[i])
            for j in adj[i]&unseen: unseen.remove(j);stack.append(j)
        groups.append(g)
    return groups

def bounds(g):
    v=[p for f in g for p in f]
    return tuple(min(p[i] for p in v) for i in range(3)),tuple(max(p[i] for p in v) for i in range(3))

def audit(path):
    gs=meshes(path)
    if len(gs)!=9: raise ValueError(f"expected 9 components got {len(gs)}")
    beds=[]; wings=[]
    for g in gs:
        lo,hi=bounds(g)
        (beds if hi[0]-lo[0]>900 else wings).append((lo,hi))
    if len(beds)!=3 or len(wings)!=6: raise ValueError("wrong part count")
    if any(abs(hi[2]-lo[2]-203.2)>.01 for lo,hi in beds): raise ValueError("foam thickness")
    foam=max(hi[2] for lo,hi in beds)
    gaps={"foam":min(lo[2]-foam-6 for lo,hi in wings),"wall":min(min(lo[0],950-hi[0])-1 for lo,hi in wings),"roof":850-max(hi[2] for lo,hi in wings)-1}
    if any(v<k for v,k in zip(gaps.values(),(10,5,5))): raise ValueError(f"sample clearance {gaps}")
    for lo,hi in wings:
        if not (hi[0]<=473 or lo[0]>=477): raise ValueError("center overlap")
    return gaps
