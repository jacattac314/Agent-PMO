"""Put the page, its scripts and one recorded run in a single file: python3 build_preview.py RUN_ID OUT.html"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
rec = json.loads((HERE / "recordings" / f"{sys.argv[1]}.json").read_text(encoding="utf-8"))
page = (HERE / "index.html").read_text(encoding="utf-8")
for name in ("emerald-convergence.js", "fixtures.js"):
    page = page.replace(f'<script src="{name}"></script>', f"<script>\n{(HERE / name).read_text(encoding='utf-8')}</script>")
data = json.dumps({k: rec[k] for k in ("run", "started", "goal", "source", "events")}, separators=(",", ":")).replace("<", "\\u003c")
page = page.replace("/*RECORDING*/", f"window.RECORDING={data}")
Path(sys.argv[2]).write_text(page, encoding="utf-8")
