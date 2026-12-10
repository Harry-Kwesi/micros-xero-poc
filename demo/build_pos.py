"""Write a standalone copy of the POS simulator (mapping embedded) to out/pos.html"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from poc.server import render_pos, ROOT
(ROOT / "out").mkdir(exist_ok=True)
(ROOT / "out/pos.html").write_bytes(render_pos())
print("wrote", ROOT / "out/pos.html")
