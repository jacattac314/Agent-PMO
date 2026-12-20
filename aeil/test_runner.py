import unittest,tempfile,sqlite3,subprocess,sys,os,json
from pathlib import Path
from runner import bound,digest,verify_manifest,notify,publish
from audit import meshes
from install_launch_agent import config
class Tests(unittest.TestCase):
    def test_clearance_improves(self): self.assertAlmostEqual(bound(340)["foam"]-bound(330)["foam"],10)
    def test_bad_clearance(self): self.assertLess(bound(310)["foam"],10)
    def test_manifest_tamper(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);(p/"a").write_text("x");(p/"evidence.sha256").write_text(digest(p/"a")+"  a\n");self.assertEqual(verify_manifest(p),1)
            (p/"a").write_text("y")
            with self.assertRaises(ValueError):verify_manifest(p)
    def test_mesh_reject_open(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"a.stl";p.write_text("vertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0")
            with self.assertRaises(ValueError):meshes(p)
    def test_event_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            db=sqlite3.connect(":memory:");db.execute("create table events(key text primary key)")
            notify(Path(d),db,"a",{"message":"one"});notify(Path(d),db,"a",{"message":"two"})
            self.assertEqual(json.loads((Path(d)/"status.json").read_text())["message"],"one")
    def test_hourly_plist(self):
        d=config("/tmp/a","/tmp/b",python="/usr/bin/python3");self.assertEqual(d["StartInterval"],3600);self.assertIn("--once",d["ProgramArguments"])
    def test_retry_budget_persists(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);root=p/"state";cmd=[sys.executable,str(Path(__file__).with_name("runner.py")),"--root",str(root),"--baseline",str(p/"missing"),"--once"]
            for i in range(4):
                r=subprocess.run(cmd,check=True,capture_output=True,text=True)
                if i: self.assertEqual(r.stdout,"")
            db=sqlite3.connect(root/"state.sqlite")
            self.assertEqual(db.execute("select count(*) from attempts").fetchone()[0],3)
            self.assertEqual(db.execute("select count(*) from events").fetchone()[0],1)
            subprocess.run(cmd+["--retry-blocked"],check=True,capture_output=True)
            self.assertEqual(db.execute("select count(*) from attempts").fetchone()[0],4)
    def test_publish_retry_local(self):
        from runner import FILES
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);remote=p/"remote.git";repo=p/"repo";out=p/"evidence";out.mkdir()
            def git(*a):return subprocess.run(["git",*map(str,a)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            git("init","--bare",remote);git("clone",remote,repo)
            git("-C",repo,"config","user.email","test@example.invalid");git("-C",repo,"config","user.name","Test")
            (repo/"init").write_text("init");git("-C",repo,"add","init");git("-C",repo,"commit","-m","init");git("-C",repo,"push","origin","HEAD")
            for f in FILES:(out/f).write_text(f)
            first=publish(repo,out);self.assertEqual(publish(repo,out),first)
            self.assertEqual(subprocess.check_output(["git","--git-dir",str(remote),"rev-parse","HEAD"],text=True).strip(),first)
if __name__=="__main__":unittest.main()
