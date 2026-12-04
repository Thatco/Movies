"""
build.py

Builds Bridge.exe with one command, run from the project's .venv:

    .venv\\Scripts\\python build.py

Three steps:

1. Icon: draws assets/bridge.svg at every size Windows asks for (16 px in
   lists up to 256 px for large icons) and packs the results into
   assets/bridge.ico. Each size is drawn from the SVG itself rather than
   shrunk from one big picture, so small sizes stay sharp.

2. PyInstaller: turns app.py into dist/Bridge/, a "one-folder" build:
   Bridge.exe plus an _internal/ folder holding Python, Qt and the code.
   (One-file builds unpack themselves to a temp folder on every start,
   which is slow, so we don't use them.)

3. Zip: dist/Bridge.zip, the folder ready to copy to another computer.

The build never touches config.json or data/. Bridge.exe keeps those next
to itself (see config.HERE), so a fresh build starts with the setup window.
Your own library moves over by copying data/ and config.json beside it.
"""

import os
import shutil
import sys
from io import BytesIO
from pathlib import Path

HERE = Path(__file__).parent
ASSETS = HERE / "assets"
SVG = ASSETS / "bridge.svg"
ICO = ASSETS / "bridge.ico"
DIST = HERE / "dist"
WORK = HERE / "build"
NAME = "Bridge"

# Every size Windows uses somewhere: 16 (title bars, lists), 20/24/32
# (taskbar at 100-200% display scaling), 40/48/64 (Explorer views), 256
# (large and extra-large icons).
ICON_SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]


def check_environment():
    """Stop early, with a helpful message, if run with the wrong Python.

    The build has to run in the project's .venv: that's where PyInstaller,
    Pillow and the slim PySide6-Essentials live. Building from the system
    Python would pack whatever extra packages happen to be installed there.
    """
    in_venv = Path(sys.prefix).resolve() == (HERE / ".venv").resolve()
    if not in_venv:
        sys.exit("Run this with the project's build Python:\n"
                 "    .venv\\Scripts\\python build.py")


def make_icon():
    """Render bridge.svg at each size and save them all in bridge.ico."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # no window needed
    from PIL import Image
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
    from PySide6.QtGui import QGuiApplication, QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    app = QGuiApplication.instance() or QGuiApplication([])  # Qt needs one to draw
    renderer = QSvgRenderer(str(SVG))
    if not renderer.isValid():
        sys.exit(f"Couldn't read {SVG}")

    images = []
    for size in ICON_SIZES:
        qimage = QImage(size, size, QImage.Format_ARGB32)
        qimage.fill(Qt.transparent)          # transparent background
        painter = QPainter(qimage)
        painter.setRenderHint(QPainter.Antialiasing)
        renderer.render(painter, QRectF(0, 0, size, size))
        painter.end()
        # Hand the picture from Qt to Pillow as PNG bytes in memory.
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.WriteOnly)
        qimage.save(buffer, "PNG")
        buffer.close()
        images.append(Image.open(BytesIO(bytes(data))).convert("RGBA"))

    # Pillow writes the largest image and takes the others from
    # append_images when their sizes match, so every size is our own render.
    biggest = images[-1]
    biggest.save(ICO, format="ICO", sizes=[(s, s) for s in ICON_SIZES],
                 append_images=images[:-1])
    print(f"Icon: {ICO.relative_to(HERE)} ({', '.join(map(str, ICON_SIZES))} px)")


def run_pyinstaller():
    """Build dist/Bridge/ from app.py."""
    import PyInstaller.__main__

    PyInstaller.__main__.run([
        str(HERE / "app.py"),
        "--name", NAME,
        "--onedir",                 # Bridge.exe + _internal/ (see the top of this file)
        "--windowed",               # a normal window program: no console window
        "--icon", str(ICO),         # the icon Explorer and the taskbar show for Bridge.exe
        # Ship assets/ too, so the running program can set its window icon.
        # The format is "source{separator}folder inside the build".
        "--add-data", f"{ASSETS}{os.pathsep}assets",
        "--distpath", str(DIST),
        "--workpath", str(WORK),
        "--specpath", str(WORK),    # keep the generated .spec file out of the project root
        "--noconfirm",              # replace the previous build without asking
        "--clean",                  # don't reuse PyInstaller's cache from earlier builds
    ])


def make_zip():
    """Zip dist/Bridge/ into dist/Bridge.zip (the folder is inside the zip)."""
    zip_base = DIST / NAME
    archive = shutil.make_archive(str(zip_base), "zip", root_dir=DIST, base_dir=NAME)
    size_mb = Path(archive).stat().st_size / 1_000_000
    print(f"Zip: {Path(archive).relative_to(HERE)} ({size_mb:.0f} MB)")


if __name__ == "__main__":
    check_environment()
    make_icon()
    run_pyinstaller()
    make_zip()
    print(f"Done. Run {(DIST / NAME / (NAME + '.exe')).relative_to(HERE)}")
