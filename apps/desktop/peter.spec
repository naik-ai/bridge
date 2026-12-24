# Build with: pyinstaller --noconfirm peter.spec   (after building apps/studio)
import sys
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

# The engine reads its own source to know when its rules have changed, and the article reader is a data file.
datas = [("../studio/dist", "studio"), *collect_data_files("peter_engine", include_py_files=True)]
binaries, hidden = [], collect_submodules("peter_engine") + collect_submodules("uvicorn")
for p in ("rapidocr", "py_mini_racer", "pdfplumber", "pdfminer", "pypdfium2", "pypdfium2_raw", "duckdb", "selectolax", "python_calamine"):
    d, b, h = collect_all(p)
    datas, binaries, hidden = datas + d, binaries + b, hidden + h

a = Analysis(["main.py"], pathex=["../engine"], datas=datas, binaries=binaries, hiddenimports=hidden,
             excludes=["tkinter", "matplotlib", "pytest", "moto", "reportlab", "nycflights13", "ruff"])
exe = EXE(PYZ(a.pure), a.scripts, [], exclude_binaries=True, name="Peter", console=False)
# The same program with a console, for --check: a windowed program on Windows has nowhere to print.
check = EXE(PYZ(a.pure), a.scripts, [], exclude_binaries=True, name="peter-check", console=True)
out = COLLECT(exe, check, a.binaries, a.datas, name="Peter")
if sys.platform == "darwin":
    app = BUNDLE(out, name="Peter.app", bundle_identifier="ai.naik.peter", info_plist={"NSHighResolutionCapable": True})
