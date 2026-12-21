from pathlib import Path

import pytest

from app.config import AppSettings, ConfigManager
from app.runtime import runtime
from app.services.face_engine import FaceEngine
from test_catalog import client, configure, image_file, job_result


def test_empty_paths_never_default_to_working_directory(client, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert client.get("/api/system/catalog/preview").status_code == 409
    assert client.post("/api/system/catalog/publish").status_code == 409
    assert client.get("/api/taste/summary").status_code == 404
    assert client.post("/api/system/catalog/publish", headers={"Origin": "https://example.org"}).status_code == 403
    assert not (tmp_path / "media").exists()
    assert not (tmp_path / "index-manifest.json").exists()
    with pytest.raises(ValueError):
        AppSettings(photo_root="../outside")


def test_reader_from_environment_cannot_promote_itself(client, monkeypatch, tmp_path):
    path = tmp_path / "reader.json"
    path.write_text('{"catalog_role":"publisher"}', encoding="utf-8-sig")
    monkeypatch.setenv("NAS_CATALOG_READONLY", "1")
    assert ConfigManager(path).settings.catalog_role == "reader"
    assert client.post("/api/system/catalog/publish").status_code == 403
    assert client.patch("/api/people/example", json={"name": "edit"}).status_code == 403
    assert client.patch("/api/system/settings", json={"catalog_role": "publisher"}).status_code == 403


def test_missing_models_defer_rest_of_batch(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    for i in range(3):
        image_file(root / f"{i}.jpg", seed=i)
    engine = FaceEngine(tmp_path / "no-weights")
    monkeypatch.setattr(runtime, "_face_engine", engine)
    for endpoint in ("import", "analyze-pending"):
        result = job_result(client, client.post("/api/photos/" + endpoint, json={
            "folder_path": str(root), "run_face_scan": True,
        }))
        assert result["analyzed"] == 0 and result["pending_analysis"] == 3
        assert len(result["errors"]) == 1 and "模型" in result["errors"][0]
    monkeypatch.setattr(engine, "detect_and_analyze", lambda *args: [])
    assert job_result(client, client.post("/api/photos/analyze-pending"))["analyzed"] == 3


def test_host_header_must_be_local(client):
    assert client.get("/api/system/info", headers={"host": "example.org"}).status_code == 400


def test_offline_model_archive_incomplete_is_rejected(tmp_path):
    import runpy
    import zipfile
    tools = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/download_models.py"))
    root = tmp_path / "weights"
    archive = tmp_path / "local.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("../other.txt", "unexpected")
        z.writestr("det_10g.onnx", b"\x08" + bytes(1024 * 1024))
    with pytest.raises(ValueError, match="缺少"):
        tools["extract"](root, archive, tools["check_models"](root)[0])
    assert not root.exists() and not (tmp_path / "other.txt").exists()
