"""Headless loopback backend entrypoint for the Electron desktop shell.

Binds 127.0.0.1:0 (or NAS_CATALOG_PORT), optionally reads a per-launch 256-bit desktop auth token
from stdin (--desktop-token-stdin) so secrets never appear in process arguments or logs, prints a
single JSON ready event on stdout once bound, and flushes/closes SQLite cleanly on shutdown.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def _read_stdin_token() -> str:
    if "--desktop-token-stdin" not in sys.argv:
        return ""
    line = sys.stdin.readline()
    return line.strip()


def _parse_port() -> int:
    for i, arg in enumerate(sys.argv):
        if arg == "--port" and i + 1 < len(sys.argv):
            return int(sys.argv[i + 1])
    raw = os.getenv("NAS_CATALOG_PORT", "0").strip()
    if raw and raw.isdigit():
        return int(raw)
    return 0


def _bind_loopback(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(128)
    sock.set_inheritable(False)
    return sock


def main() -> int:
    token = _read_stdin_token()
    if "--desktop-token-stdin" in sys.argv and not token:
        return 2
    if token:
        os.environ["NAS_CATALOG_DESKTOP_TOKEN"] = token
    os.environ["NAS_CATALOG_DESKTOP"] = "1"

    dist_index = ROOT / "frontend" / "dist" / "index.html"
    if not dist_index.is_file():
        print(json.dumps({"ready": False, "error": "前端构建产物缺失 (frontend/dist/index.html)"}), flush=True)
        return 1

    port = _parse_port()
    sock = _bind_loopback(port)
    actual_port = sock.getsockname()[1]

    from app.main import app, register_shutdown_hook
    from app.runtime import runtime
    from app.services.jobs import job_manager
    from app.services.face_learning import face_learner_scheduler

    config = uvicorn.Config(app, host="127.0.0.1", port=actual_port, access_log=False, log_level="warning")
    server = uvicorn.Server(config)

    def cancel_background_work() -> None:
        try:
            from app.services import catalog, sync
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

    def request_shutdown() -> None:
        server.should_exit = True

    register_shutdown_hook(request_shutdown)

    # Also watch stdin EOF in desktop mode so closing the pipe triggers graceful shutdown
    if "--desktop-token-stdin" in sys.argv:
        def watch_stdin() -> None:
            try:
                while os.read(sys.stdin.fileno(), 1):
                    pass
            except Exception:
                pass
            cancel_background_work()
            server.should_exit = True

        threading.Thread(target=watch_stdin, name="stdin-shutdown", daemon=True).start()

    def announce_ready() -> None:
        while not server.started:
            if server.should_exit:
                return
            time.sleep(0.05)
        print(json.dumps({"ready": True, "port": actual_port, "pid": os.getpid()}), flush=True)

    threading.Thread(target=announce_ready, name="announce-ready", daemon=True).start()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: request_shutdown())
            except Exception:
                pass
        server.run(sockets=[sock])
    finally:
        try:
            cancel_background_work()
            deadline = time.monotonic() + 8.0
            while job_manager.busy() and time.monotonic() < deadline:
                time.sleep(0.05)
            face_learner_scheduler.wait_idle(max(0.5, deadline - time.monotonic()))
        except Exception:
            pass
        try:
            if runtime._db is not None:
                runtime._db.checkpoint_passive()
                runtime._db.close()
                runtime._db = None
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass

    return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
