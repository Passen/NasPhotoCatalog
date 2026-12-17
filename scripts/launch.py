"""Start the loopback UI only after this process has bound its port."""
import os
from pathlib import Path
import sys
import threading
import time
import webbrowser

import uvicorn

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "backend"))
reader = os.getenv("NAS_CATALOG_READER") == "1" or os.getenv("AUTOSELECTZP_READER") == "1"
value = os.getenv("NAS_CATALOG_READER_PORT" if reader else "NAS_CATALOG_PORT") or ("8765" if reader else "8766")
if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 65535:
    raise SystemExit("端口号需在 1 到 65535 之间")
if not (root / "frontend" / "dist" / "index.html").is_file():
    raise SystemExit("前端文件不完整，请重新解压或构建 frontend/dist")


def open_when_ready(server):
    while not server.started:
        time.sleep(.1)
    webbrowser.open(f"http://127.0.0.1:{value}/")


if __name__ == "__main__":
    server = uvicorn.Server(uvicorn.Config("app.main:app", host="127.0.0.1", port=int(value)))
    if "--no-browser" not in sys.argv:
        threading.Thread(target=open_when_ready, args=(server,), daemon=True).start()
    server.run()
    if not server.started:
        raise SystemExit(1)
