"""Put the page, its scripts and recorded runs in a single file: python3 build_preview.py OUT.html RUN_ID [RUN_ID ...]"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
recs = [json.loads((HERE / "recordings" / f"{r}.json").read_text(encoding="utf-8")) for r in sys.argv[2:]]
page = (HERE / "index.html").read_text(encoding="utf-8")
for name in ("emerald-convergence.js", "fixtures.js"):
    page = page.replace(f'<script src="{name}"></script>', f"<script>\n{(HERE / name).read_text(encoding='utf-8')}</script>")
data = json.dumps([{k: r[k] for k in ("run", "started", "goal", "source", "events")} for r in recs], separators=(",", ":")).replace("<", "\\u003c")
page = page.replace("/*RECORDING*/", f"window.RECORDINGS={data}")
Path(sys.argv[1]).write_text(page, encoding="utf-8")
