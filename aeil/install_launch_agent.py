"""Install a per-user hourly launch agent. Run on the target Mac only."""
import argparse, os, pathlib, plistlib, subprocess, sys
def config(root, baseline, repo=None, python=sys.executable, runner=None):
    root=pathlib.Path(root).expanduser().resolve();baseline=pathlib.Path(baseline).expanduser().resolve()
    args=[python,str(runner or pathlib.Path(__file__).with_name("runner.py").resolve()),"--root",str(root),"--baseline",str(baseline),"--once"]
    if repo:args+=["--evidence-repo",str(pathlib.Path(repo).expanduser().resolve())]
    return {"Label":"com.hermes.modely-aeil","ProgramArguments":args,"RunAtLoad":True,"StartInterval":3600,"StandardOutPath":str(root/"hourly.log"),"StandardErrorPath":str(root/"hourly.error.log"),"EnvironmentVariables":{"PATH":"/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}}
def main():
    p=argparse.ArgumentParser();p.add_argument("--root",required=True);p.add_argument("--baseline",required=True);p.add_argument("--evidence-repo");p.add_argument("--print-only",action="store_true");a=p.parse_args()
    d=config(a.root,a.baseline,a.evidence_repo)
    if a.print_only:print(plistlib.dumps(d).decode());return
    if sys.platform!="darwin":raise SystemExit("Install must run on Mac Studio")
    root=pathlib.Path(a.root).expanduser();root.mkdir(parents=True,exist_ok=True)
    if not pathlib.Path(a.baseline).expanduser().joinpath("evidence.sha256").is_file():raise SystemExit("Baseline manifest missing")
    dest=pathlib.Path.home()/"Library/LaunchAgents/com.hermes.modely-aeil.plist";dest.parent.mkdir(parents=True,exist_ok=True)
    if dest.exists():raise SystemExit("Existing launch agent; bootout and review before replacement")
    dest.write_bytes(plistlib.dumps(d))
    subprocess.run(["launchctl","bootstrap",f"gui/{os.getuid()}",str(dest)],check=True)
    print("Hourly launch agent loaded:",dest)
if __name__=="__main__":main()
