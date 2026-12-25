#!/usr/bin/env python3
"""Persistent, bounded local evidence worker. No vehicle or remote command interface."""
import argparse, csv, datetime as dt, fcntl, hashlib, itertools, json, math, os, shutil, sqlite3, subprocess, sys, time, uuid
from pathlib import Path
from audit import audit, meshes, bounds
JOB="v36-wing-clearance-r1"
FILES=("summary.json","audit.csv","motion.scad","motion.mp4","manifest.sha256")

def digest(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def atomic(p,obj):
    tmp=p.with_suffix(".tmp");tmp.write_text(json.dumps(obj,indent=2));os.replace(tmp,p)
def verify_manifest(root, name="evidence.sha256"):
    count=0
    for line in (root/name).read_text().splitlines():
        h,n=line.split(maxsplit=1); n=n.lstrip("*");p=(root/n).resolve()
        if root.resolve() not in p.parents or digest(p)!=h: raise ValueError("bad manifest: "+n)
        count+=1
    if not count: raise ValueError("empty manifest")
    return count

def run(args,cwd,log,timeout=90):
    with open(log,"a") as f:
        f.write("\n$ "+repr(args)+"\n");f.flush()
        subprocess.run(args,cwd=cwd,stdout=f,stderr=subprocess.STDOUT,check=True,timeout=timeout)

def tool(name, alternatives=()):
    for p in [shutil.which(name),*alternatives]:
        if p and Path(p).is_file(): return str(p)
    raise RuntimeError("missing dependency: "+name)

def bound(start,pivot=17,length=450):
    # Expanded rectangular panel moves flat then rotates down at 810.
    radius=math.hypot(length+1,10)
    return {"foam":min(start-10,810-radius)-308.2,"wall":pivot-math.hypot(1,10),"roof":850-810-math.hypot(1,10),"half_seam":475-pivot-radius}

def render(paths,out,ffmpeg,ffprobe):
    from PIL import Image, ImageDraw, ImageFont
    folder=out/"frames";folder.mkdir()
    # Fixed isometric projection of actual STL triangles. Painter ordering only.
    def proj(p):
        x,y,z=p;return (500+.38*(x-.49*y),620-.11*x-.075*y-.30*z)
    try: font=ImageFont.truetype("DejaVuSans.ttf",22)
    except OSError: font=ImageFont.load_default()
    for j,path in enumerate(paths):
        im=Image.new("RGB",(1000,720),"#101923");d=ImageDraw.Draw(im);faces=[]
        for g in meshes(path):
            lo,hi=bounds(g); bed=hi[0]-lo[0]>900
            for face in g:
                depth=sum(-.49*p[0]-p[1]+.4297*p[2] for p in face)/3
                faces.append((depth,face,"#e4d9c3" if bed else "#9b6847"))
        for _,face,color in sorted(faces,key=lambda f:f[0]):
            points=[proj(p) for p in face]
            if not all(20<=x<=980 and 100<=y<=640 for x,y in points):raise ValueError("render framing failed")
            d.polygon(points,fill=color,outline="#53606b")
        d.text((25,22),"MODEL Y / V37 trajectory refinement",fill="white",font=font)
        d.text((25,55),f"CAD pose {j+1}/{len(paths)} | 3 mattress sections + 6 walnut wings",fill="#b6c7d9",font=font)
        d.text((25,660),"Concept only: seats, TV, upper articulation, storage lift not modeled.",fill="#f0bc76",font=font)
        im.save(folder/f"{j:03}.png")
    # forward/reverse with each frame held 0.5s; 21 poses = 20 s
    seq=paths+paths[-2:0:-1]
    for i,p in enumerate(seq):
        j=paths.index(p);shutil.copyfile(folder/f"{j:03}.png",folder/f"seq{i:03}.png")
    run([ffmpeg,"-y","-framerate","2","-i",str(folder/"seq%03d.png"),"-r","24","-pix_fmt","yuv420p","-c:v","libx264",str(out/"motion.mp4")],out,out/"video.log")
    run([ffprobe,"-v","error","-show_entries","format=duration,size","-of","json",str(out/"motion.mp4")],out,out/"video.log")
    run([ffmpeg,"-v","error","-i",str(out/"motion.mp4"),"-f","null","-"],out,out/"video.log")
    shutil.rmtree(folder)

def attempt(root,baseline,out,start):
    count=verify_manifest(baseline)
    scad=(baseline/"motion.scad").read_text()
    if "h=330+480*min(2*t,1)" not in scad: raise ValueError("unsupported baseline geometry")
    for n in ("REQUIREMENTS.md","GATES.md"):
        shutil.copyfile(baseline/n,out/n)
    openscad=tool("openscad",("/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD",))
    ffmpeg=tool("ffmpeg",("/opt/homebrew/bin/ffmpeg","/usr/local/bin/ffmpeg"))
    ffprobe=tool("ffprobe",("/opt/homebrew/bin/ffprobe","/usr/local/bin/ffprobe"))
    new=bound(start);old=bound(330)
    if new["foam"]<=old["foam"] or any(new[k]<v for k,v in {"foam":10,"wall":5,"roof":5,"half_seam":2}.items()): raise ValueError("analytic rejection")
    source=scad.replace("h=330+480*min(2*t,1)",f"h={start}+{810-start}*min(2*t,1)")
    (out/"motion.scad").write_text(source)
    paths=[]; rows=[]
    for i in range(21):
        p=out/f"pose_{i:02}.stl"
        run([openscad,"--export-format","asciistl","-D",f"t={i/20}","-o",str(p),str(out/"motion.scad")],out,out/"cad.log")
        rows.append({"pose":i/20,**audit(p)});paths.append(p)
    with (out/"audit.csv").open("w") as f:
        w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
    render(paths,out,ffmpeg,ffprobe)
    summary={"job":JOB,"baseline_files_verified":count,"old_bound":old,"new_bound":new,"poses_audited":len(rows),"gate_progress":"3/12 historical; unchanged","scope":"partial wing trajectory only; vehicle envelope hypothetical","unimplemented":["seat movement","upper articulation","TV","storage lift","actual guides"],"start_mm":start}
    atomic(out/"summary.json",summary)
    atomic(out/"decision.json",{"accepted":"component improvement only","gate_promoted":False})
    (out/"manifest.sha256").write_text("".join(f"{digest(p)}  {p.name}\n" for p in sorted(out.iterdir()) if p.is_file() and p.name!="manifest.sha256"))
    verify_manifest(out,"manifest.sha256")
    return summary

def notify(root,db,key,payload):
    if db.execute("select 1 from events where key=?",(key,)).fetchone(): return
    atomic(root/"status.json",payload)
    print(json.dumps(payload),flush=True)
    if sys.platform=="darwin":
        # argument-based AppleScript; no interpolation of text into program.
        subprocess.run(["osascript","-e","on run argv","-e",'display notification (item 1 of argv) with title "Hermes AEIL"','-e',"end run",payload["message"]],check=False,timeout=10)
    db.execute("insert into events values(?)",(key,));db.commit()

def publish(repo,out):
    repo=repo.resolve()
    def git(*a):return subprocess.check_output(["git","-C",str(repo),*a],text=True,stderr=subprocess.STDOUT,timeout=60).strip()
    git("rev-parse","--is-inside-work-tree")
    # recover a locally committed but unpushed evidence attempt
    rel=Path("model-y-evidence")/out.name; dst=repo/rel
    if git("status","--porcelain"): raise RuntimeError("evidence checkout is dirty; resolve before publishing")
    if not dst.exists():
        dst.mkdir(parents=True)
        for f in FILES: shutil.copyfile(out/f,dst/f)
        # retain complete evidence manifest locally; published subset has its own manifest
        (dst/"published.sha256").write_text("".join(f"{digest(dst/f)}  {f}\n" for f in FILES))
        git("add","--",str(rel));git("commit","-m",f"AEIL evidence {out.name}","--",str(rel))
    else:
        for f in FILES:
            if digest(dst/f)!=digest(out/f): raise ValueError("existing remote evidence mismatch")
    git("push","origin","HEAD")
    return git("rev-parse","HEAD")

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--root",type=Path,required=True);ap.add_argument("--baseline",type=Path,required=True);ap.add_argument("--once",action="store_true");ap.add_argument("--evidence-repo",type=Path);ap.add_argument("--retry-blocked",action="store_true");a=ap.parse_args()
    root=a.root.expanduser().resolve();root.mkdir(parents=True,exist_ok=True)
    baseline=a.baseline.expanduser().resolve()
    with (root/"runner.lock").open("a") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        db=sqlite3.connect(root/"state.sqlite");db.execute("pragma journal_mode=WAL")
        db.executescript("create table if not exists attempts(id text primary key, job text, status text, path text, detail text, published text);create table if not exists events(key text primary key);")
        db.execute("update attempts set status='interrupted' where status='running'");db.commit()
        accepted=db.execute("select id,path from attempts where job=? and status='accepted'",(JOB,)).fetchone()
        if not accepted:
            # Persist attempt count across process restarts; explicit retry after blocker resolution.
            if a.retry_blocked:
                db.execute("update attempts set job=job||'-archived' where job=? and status!='accepted'",(JOB,));db.commit()
            used=db.execute("select count(*) from attempts where job=? and status in ('rejected','interrupted')",(JOB,)).fetchone()[0]
            for start in (340,345,350)[min(used,3):]:
                ident=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8];out=root/"evidence"/ident;out.mkdir(parents=True)
                db.execute("insert into attempts values(?,?,?,?,?,null)",(ident,JOB,"running",str(out),""));db.commit()
                try:summary=attempt(root,baseline,out,start)
                except Exception as e:
                    (out/"failure.txt").write_text(str(e));db.execute("update attempts set status='rejected',detail=? where id=?",(str(e),ident));db.commit()
                    if isinstance(e,(FileNotFoundError,RuntimeError)) or "manifest" in str(e):break
                    continue
                db.execute("update attempts set status='accepted',detail=? where id=?",(json.dumps(summary),ident));db.commit();accepted=(ident,str(out))
                notify(root,db,ident,{"type":"progress","message":"Verified component improvement; gates unchanged","evidence":str(out),"video":str(out/"motion.mp4"),"summary":summary});break
            if not accepted:
                last=db.execute("select detail from attempts where job=? order by rowid desc limit 1",(JOB,)).fetchone()[0]
                notify(root,db,"blocked:"+last,{"type":"blocker","message":last})
        if accepted:
            ident,p=accepted;out=Path(p)
            try:verify_manifest(out,"manifest.sha256")
            except Exception as e:
                notify(root,db,"integrity:"+ident,{"type":"blocker","message":str(e)});return
            notify(root,db,ident,{"type":"progress","message":"Verified component improvement; gates unchanged","evidence":str(out),"video":str(out/"motion.mp4"),"summary":json.loads((out/"summary.json").read_text())})
            if a.evidence_repo and not db.execute("select published from attempts where id=?",(ident,)).fetchone()[0]:
                try:commit=publish(a.evidence_repo,out)
                except Exception as e:notify(root,db,"publish:"+type(e).__name__,{"type":"blocker","message":"Evidence upload failed; verify checkout status and authenticated origin ( "+type(e).__name__+" )"})
                else:
                    db.execute("update attempts set published=? where id=?",(commit,ident));db.commit()
                    notify(root,db,"published:"+ident,{"type":"published","message":"Git evidence pushed","commit":commit,"video":str(out/"motion.mp4")})
            # No repeated status notifications; next job requires additional adapter.
if __name__=="__main__":main()
