from __future__ import annotations

import asyncio
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import config_manager
from .routers import people, photos, system
from .services.jobs import job_manager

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


@app.middleware("http")
async def catalog_access(request, call_next):
    # Reject cross-site form submissions as well as non-UI fetches on this loopback service.
    origin = request.headers.get("origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        if origin not in {f"http://127.0.0.1:{request.url.port}", f"http://localhost:{request.url.port}",
                          "http://localhost:5173", "http://127.0.0.1:5173"}:
            return JSONResponse({"detail": "请从本机应用页面发起操作"}, status_code=403)
    path = request.url.path.rstrip("/")
    # Local search may fill its private cache but never modifies shared catalog data.
    if (
        request.method in ("GET", "HEAD", "OPTIONS")
        or (request.method == "POST" and path == "/api/system/catalog/cancel")
        or path.startswith("/api/system/jobs/")
        or (request.method == "POST" and path in {"/api/system/pick-folder", "/api/photos/similar"})
        or (request.method == "POST" and re.fullmatch(r"/api/photos/[^/]+/reveal", path))
    ):
        return await call_next(request)

    async with _write_lock:
        settings = config_manager.settings
        if path.startswith("/api/system/folders/") and settings.catalog_role != "publisher":
            return JSONResponse({"detail": "只有 NAS 维护端可管理原片目录"}, status_code=403)
        if settings.catalog_role == "reader" and path not in {
            "/api/photos/export",
            "/api/system/settings",
            "/api/system/catalog/sync",
            "/api/system/open-folder",
        }:
            return JSONResponse({"detail": "查阅端不能修改索引，请在维护端操作"}, status_code=403)
        if job_manager.busy() and (
            path.startswith("/api/system/folders/")
            or (settings.catalog_role == "publisher" and (path.startswith("/api/people") or request.method == "DELETE"))
            or path in {
                "/api/system/settings",
                "/api/photos/import",
                "/api/photos/analyze-pending",
                "/api/photos/export",
                "/api/system/catalog/publish",
                "/api/system/catalog/sync",
            }
        ):
            return JSONResponse({"detail": "请等当前任务结束再操作"}, status_code=409)
        return await call_next(request)


# Reject external Host headers even when the connection reaches loopback.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False)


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
