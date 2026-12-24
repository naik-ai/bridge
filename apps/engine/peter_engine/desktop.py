"""The app in a window of its own. The engine runs inside it, answers only to this computer, and stops with it.

peter-desktop                 open the app
peter-desktop -w FOLDER       keep the data in another folder
peter-desktop --check         prove that this installation works, without opening a window
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import multiprocessing
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from pathlib import Path

import httpx


def ui() -> Path:
    packed = getattr(sys, "_MEIPASS", None)
    return Path(packed) / "studio" if packed else Path(__file__).resolve().parents[2] / "studio" / "dist"


def start(workspace: Path) -> str:
    """Start the engine on a free port and wait until it answers."""
    import uvicorn

    from .api import create

    server = uvicorn.Server(uvicorn.Config(create(workspace, ui()), host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(600):
        if server.started:
            return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        time.sleep(0.05)
    raise RuntimeError("The engine did not start")


def check() -> int:
    """Every part that packaging tends to break: helper processes, each reader, the screens, exports and evidence."""
    import openpyxl

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        src = Path(d) / "in"
        src.mkdir()
        for i in range(14):  # enough files that helper processes read them
            rows = "".join(f"2024-{m:02d}-01,Supplier {i},{m * 100 + i}.50\n" for m in range(1, 13))
            (src / f"spend_{i}.csv").write_text("payment_date,supplier_name,amount\n" + rows, encoding="utf-8")
        book = openpyxl.Workbook()
        book.active.append(["product_code", "product_name", "price"])
        for i in range(20):
            book.active.append([f"P{i:03}", f"Thing {i}", i + 0.5])
        book.save(src / "products.xlsx")
        (src / "places.json").write_text(
            json.dumps([{"town": f"T{i}", "people": i * 10} for i in range(20)]), encoding="utf-8"
        )
        story = "".join(
            f"<p>Paragraph {i} of the report says that the town opened a new bridge and that people liked it.</p>"
            for i in range(12)
        )
        page = f"<html><head><title>A new bridge</title></head><body><article><h1>A new bridge</h1>{story}</article></body></html>"
        (src / "story.html").write_text(page, encoding="utf-8")
        _picture(src / "scan.png")
        c = httpx.Client(base_url=start(Path(d) / "ws"), timeout=120)
        c.post("/api/add", json={"path": str(src)}).raise_for_status()
        c.post("/api/build").raise_for_status()
        while (s := c.get("/api/state").json())["job"]["running"]:
            time.sleep(0.1)
        if not s["summary"]:
            print(json.dumps(s["job"], indent=2))
            return 1
        got = {t["name"]: t["rows"] for t in c.get("/api/graph").json()["tables"]}
        packed = c.get("/api/export/csv").content
        names = zipfile.ZipFile(io.BytesIO(packed)).namelist()
        amounts = 0.0
        for n in names:
            if n.endswith(".csv"):
                with zipfile.ZipFile(io.BytesIO(packed)).open(n) as f:
                    amounts += sum(
                        float(r["amount"]) for r in csv.DictReader(io.TextIOWrapper(f, "utf-8")) if "amount" in r
                    )
        want = sum(m * 100 + i + 0.5 for i in range(14) for m in range(1, 13))
        problems = [f["path"] for f in c.get("/api/graph").json()["files"] if f["status"] not in ("parsed",)]
        results = {
            "build": s["job"]["error"] or "ok",
            "tables": got,
            "every file read": problems or "ok",
            "payments exported": "ok" if abs(amounts - want) < 0.01 else f"{amounts} instead of {want}",
            "scan and page read": "ok"
            if s["summary"]["rows"]["loaded"] == 14 * 12 + 20 + 20 + 4 + 1
            else s["summary"]["rows"],
            "excel export": c.get("/api/export/xlsx").status_code,
            "screens": "ok" if '<div id="root">' in c.get("/").text else "missing",
        }
        print(json.dumps(results, indent=2))
        good = (
            not problems and results["build"] == results["payments exported"] == results["scan and page read"] == "ok"
        )
        return 0 if good and results["screens"] == "ok" and results["excel export"] == 200 else 1


def _picture(to: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont

    im = Image.new("RGB", (900, 330), "white")
    d, font = ImageDraw.Draw(im), ImageFont.load_default(28)
    rows = [
        ("Region", "Orders", "Returns"),
        ("North", "120", "14"),
        ("South", "240", "35"),
        ("East", "310", "46"),
        ("West", "455", "57"),
    ]
    for y, row in enumerate(rows):
        for x, v in enumerate(row):
            d.rectangle((20 + x * 280, 20 + y * 56, 300 + x * 280, 76 + y * 56), outline="black", width=2)
            d.text((40 + x * 280, 30 + y * 56), v, fill="black", font=font)
    im.save(to)


def main() -> None:
    multiprocessing.freeze_support()
    ap = argparse.ArgumentParser(prog="peter-desktop")
    ap.add_argument("-w", "--workspace", default=str(Path.home() / "Peter"))
    ap.add_argument("--check", action="store_true")
    a, _ = ap.parse_known_args()
    if a.check:
        sys.exit(check())
    at = start(Path(a.workspace))
    try:
        import webview

        webview.settings["ALLOW_DOWNLOADS"] = True
        webview.create_window("Peter", at, width=1440, height=900, min_size=(390, 600), text_select=True)
        webview.start()
    except Exception as e:  # no window system or web view on this computer: the browser does the same job
        print(f"Opening in the browser instead ({e}). Close this window to stop.", file=sys.stderr)
        webbrowser.open(at)
        threading.Event().wait()


if __name__ == "__main__":
    main()
