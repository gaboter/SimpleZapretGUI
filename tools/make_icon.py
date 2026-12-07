"""Генерирует assets/icon.ico — свич обхода во включённом положении (запускается перед сборкой)."""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402
from PIL import Image  # noqa: E402

app = QApplication([])
from simplezapretgui.ui.switch import switch_pixmap  # noqa: E402

out = ROOT / "assets"
out.mkdir(exist_ok=True)
# каждый размер рисуется отдельно (а не уменьшается из 256) — так тонкие линии остаются чёткими
frames = []
for size in (256, 128, 64, 48, 32, 24, 16):
    tmp = out / f"_icon{size}.png"
    switch_pixmap(size, "on").save(str(tmp))
    frames.append(Image.open(tmp).convert("RGBA"))
    tmp.unlink()
frames[0].save(out / "icon.ico", sizes=[f.size for f in frames], append_images=frames[1:])
print("assets/icon.ico created")
