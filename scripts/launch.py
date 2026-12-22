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
reader = any(os.getenv(k) == "1" for k in ("NAS_CATALOG_READONLY", "NAS_CATALOG_READER", "AUTOSELECTZP_READER"))
value = os.getenv("NAS_CATALOG_READER_PORT" if reader else "NAS_CATALOG_PORT") or ("8765" if reader else "8766")
if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 65535:
    raise SystemExit("端口号需在 1 到 65535 之间")
if not (root / "frontend" / "dist" / "index.html").is_file():
    raise SystemExit("前端文件不完整，请重新解压或构建 frontend/dist")


def open_when_ready(server):
    while not server.started:
        if server.should_exit:
            return
        time.sleep(.1)
    webbrowser.open(f"http://127.0.0.1:{value}/")


if __name__ == "__main__":
    from app.runtime import LibraryBusy, runtime
    try:
        _ = runtime.db
    except LibraryBusy as exc:
        raise SystemExit(str(exc)) from exc
    from app.services import catalog, sync
    from app.services.face_learning import face_learner_scheduler
    from app.services.jobs import job_manager

    def _sync_or_transfer_active() -> bool:
        try:
            if sync.get_sync_progress().get("active"):
                return True
        except Exception:
            pass
        try:
            if catalog.get_transfer_progress().get("active"):
                return True
        except Exception:
            pass
        return False

    server = uvicorn.Server(uvicorn.Config("app.main:app", host="127.0.0.1", port=int(value)))
    if "--no-browser" not in sys.argv:
        threading.Thread(target=open_when_ready, args=(server,), daemon=True).start()
    try:
        server.run()
    finally:
        workers_stopped = True
        try:
            try:
                if sync.get_sync_progress().get("active"):
                    sync.cancel_sync()
                if catalog.get_transfer_progress().get("active"):
                    catalog.cancel_transfer()
            except Exception:
                pass
            try:
                for job in job_manager.list_recent(limit=200):
                    if job.status in ("queued", "running"):
                        job_manager.cancel(job.id)
            except Exception:
                pass
            try:
                face_learner_scheduler.cancel_for(None)
            except Exception:
                pass
            deadline = time.monotonic() + 8.0
            while (job_manager.busy() or _sync_or_transfer_active()) and time.monotonic() < deadline:
                time.sleep(0.05)
            learner_idle = face_learner_scheduler.wait_idle(max(0.2, deadline - time.monotonic()))
            if job_manager.busy() or _sync_or_transfer_active() or not learner_idle:
                workers_stopped = False
        except Exception:
            workers_stopped = False
        if workers_stopped:
            try:
                with runtime._lock:
                    if runtime._db is not None:
                        runtime._db.checkpoint_passive()
                        runtime._db.close()
                        runtime._db = None
            except Exception:
                pass
        else:
            print("Warning: background worker still active at shutdown; skipping SQLite close.", file=sys.stderr, flush=True)
    if not server.started:
        raise SystemExit(1)
