from __future__ import annotations

import asyncio
import os
import hmac
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import config_manager
from .routers import people, photos, system
from .services import catalog, sync
from .services.jobs import job_manager
from .services.review_actions import StaleReview

app = FastAPI(title="NasPhotoCatalog", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:8766",
        "http://localhost:8766",
        "http://127.0.0.1:8765",
        "http://localhost:8765",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_write_lock = asyncio.Lock()
_shutdown_hook = None
_EXCLUSIVE_JOB_PATHS = frozenset({
    "/api/photos/import",
    "/api/photos/analyze-pending",
    "/api/photos/export",
    "/api/system/settings",
    "/api/system/issues/audit",
    "/api/system/issues/retry",
    "/api/system/folders/scan",
    "/api/system/folders/add",
    "/api/system/folders/remove",
    "/api/system/sync/run",
    "/api/system/sync/rollback",
    "/api/system/sync/cleanup",
    "/api/system/sync/purge-embeddings",
    "/api/system/sync/conflicts/resolve-all",
    "/api/system/catalog/publish",
    "/api/system/catalog/sync",
})
_EXCLUSIVE_JOB_RE = re.compile(r"^/api/system/sync/conflicts/[^/]+/resolve$")
_PEOPLE_PATCH_ALLOW_RE = re.compile(r"^/api/people/[^/]+$")
_PEOPLE_POST_ALLOW_RE = re.compile(
    r"^/api/people/(?:undo-batch|categories/rename|[^/]+/cover|faces/(?:batch-action|[^/]+/(?:assign|reject|toggle-background|undo))|clusters/(?:[^/]+/name|reject-merge))$"
)


def _is_exclusive_job_path(path: str) -> bool:
    return path in _EXCLUSIVE_JOB_PATHS or bool(_EXCLUSIVE_JOB_RE.fullmatch(path))


def _allows_concurrent_people_edit(method: str, path: str) -> bool:
    if method == "PATCH":
        return bool(_PEOPLE_PATCH_ALLOW_RE.fullmatch(path))
    if method == "POST":
        return bool(_PEOPLE_POST_ALLOW_RE.fullmatch(path))
    return False


def register_shutdown_hook(fn):
    global _shutdown_hook
    _shutdown_hook = fn


def trigger_shutdown():
    if _shutdown_hook:
        _shutdown_hook()


@app.middleware("http")
async def catalog_access(request, call_next):
    token = os.getenv("NAS_CATALOG_DESKTOP_TOKEN")
    if token and request.url.path.startswith("/api/") and not hmac.compare_digest(
        request.headers.get("X-Desktop-Token", "").encode(), token.encode()
    ):
        return JSONResponse({"detail": "Desktop authentication required"}, status_code=403)
    # Reject cross-site form submissions as well as non-UI fetches on this loopback service.
    origin = request.headers.get("origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        if origin not in {f"http://127.0.0.1:{request.url.port}", f"http://localhost:{request.url.port}",
                          "http://localhost:5173", "http://127.0.0.1:5173"}:
            return JSONResponse({"detail": "请从本机应用页面发起操作"}, status_code=403)
    path = request.url.path.rstrip("/")
    # Local search may fill its private cache but never modifies shared catalog data.
    if request.method == "POST" and path == "/api/photos/similar":
        if sync.get_sync_progress().get("active") or catalog.get_transfer_progress().get("active"):
            return JSONResponse({"detail": "正在执行 NAS 同步或传输，请稍候再操作"}, status_code=409)
        return await call_next(request)
    if (
        request.method in ("GET", "HEAD", "OPTIONS")
        or (request.method == "POST" and path in {"/api/system/catalog/cancel", "/api/system/sync/cancel", "/api/system/shutdown"})
        or path.startswith("/api/system/jobs/")
        or (request.method == "POST" and path in {"/api/system/pick-folder", "/api/system/open-folder", "/api/photos/export/estimate", "/api/system/sync/probe"})
        or (request.method == "POST" and re.fullmatch(r"/api/(?:photos|system/issues)/[^/]+/reveal", path))
    ):
        return await call_next(request)

    if sync.get_sync_progress().get("active") or catalog.get_transfer_progress().get("active"):
        return JSONResponse({"detail": "正在执行 NAS 同步或传输，请稍候再操作"}, status_code=409)

    async with _write_lock:
        settings = config_manager.settings
        if settings.is_readonly and path not in {
            "/api/photos/export",
            "/api/system/settings",
            "/api/system/catalog/sync",
        }:
            return JSONResponse({"detail": "当前工作站为只读模式"}, status_code=403)
        if _is_exclusive_job_path(path):
            if job_manager.busy():
                return JSONResponse({"detail": "请等当前任务结束再操作"}, status_code=409)
        elif job_manager.busy_writing() and not (
            _allows_concurrent_people_edit(request.method, path)
            and job_manager.allows_people_edits()
        ):
            return JSONResponse({"detail": "请等当前任务结束再操作"}, status_code=409)
        return await call_next(request)


# Reject external Host headers even when the connection reaches loopback.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False)


@app.exception_handler(StaleReview)
async def stale_review(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(FileNotFoundError)
async def source_missing(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=404)


app.include_router(photos.router)
app.include_router(people.router)
app.include_router(system.router)

FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if FRONTEND_DIST.exists():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        candidate = (FRONTEND_DIST / full_path).resolve()
        if full_path and candidate.is_relative_to(FRONTEND_DIST) and candidate.is_file():
            return FileResponse(str(candidate))
        return FileResponse(str(FRONTEND_DIST / "index.html"))
