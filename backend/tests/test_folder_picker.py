import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.main import _write_lock, app
from app.services import folder_picker


@pytest.mark.parametrize("selected", ["", r"D:\Photos\Event '26", r"\\NAS\Photos\2026"])
def test_browse_returns_exact_path_without_holding_catalog_lock(monkeypatch, selected):
    seen = []

    def fake_dialog(title: str, initial: str = "") -> str:
        seen.append(title)
        assert not _write_lock.locked()
        return selected

    monkeypatch.setattr(folder_picker, "_show_dialog", fake_dialog)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        res = client.post("/api/system/pick-folder", params={"title": "选择共享目录"})
    assert res.status_code == 200
    assert res.json() == {"path": selected}
    assert seen == ["选择共享目录"]


def test_browse_rejects_duplicate_and_recovers_after_failure(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def slow_then_fail(title: str, initial: str = "") -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert release.wait(5)
            raise OSError("dialog canceled by shell")
        return r"\\NAS\Photos\Recovered"

    monkeypatch.setattr(folder_picker, "_show_dialog", slow_then_fail)
    with TestClient(app, base_url="http://127.0.0.1") as client, ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, "/api/system/pick-folder")
        assert entered.wait(5)
        second = client.post("/api/system/pick-folder")
        release.set()
        first_res = first.result(timeout=5)
        third_res = client.post("/api/system/pick-folder")

    assert second.status_code == 409
    assert first_res.status_code == 500
    assert third_res.status_code == 200
    assert third_res.json() == {"path": r"\\NAS\Photos\Recovered"}


def test_browse_does_not_wait_for_active_write_lock(monkeypatch):
    monkeypatch.setattr(folder_picker, "_show_dialog", lambda title, initial="": r"\\NAS\Photos\Fast")

    async def probe():
        await _write_lock.acquire()
        try:
            start = time.perf_counter()
            with TestClient(app, base_url="http://127.0.0.1") as client:
                res = client.post("/api/system/pick-folder")
            return res.status_code, res.json(), time.perf_counter() - start
        finally:
            _write_lock.release()

    status, body, elapsed = asyncio.run(probe())
    assert status == 200
    assert body == {"path": r"\\NAS\Photos\Fast"}
    assert elapsed < 2.0
