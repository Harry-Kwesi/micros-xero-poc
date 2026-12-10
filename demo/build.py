"""Embed the latest out/run.json into the demo page -> out/demo.html"""
import json
from pathlib import Path
root = Path(__file__).resolve().parent.parent
rows = json.loads((root / "out/run.json").read_text())
html = (root / "demo/template.html").read_text().replace("__DATA__", json.dumps(rows).replace("</", "<\\/"))
(root / "out/demo.html").write_text(html)
print("wrote", root / "out/demo.html")
