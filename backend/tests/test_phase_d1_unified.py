import ctypes
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request, urlopen

import pytest

from app.config import AppSettings
from app.routers import people
from app.runtime import runtime
from app.services.media_store import MediaStore
from test_catalog import client
from test_phase_c_ux import album


@pytest.mark.parametrize("role", ["publisher", "reader"])
def test_existing_workspace(tmp_path, role):
    settings = AppSettings(library_dir=str(tmp_path / "lib"), photo_root=str(tmp_path / "photos"),
                           index_share=str(tmp_path / "share"))
    key = os.path.normcase(settings.photo_root)
    if role == "reader":
        key += "|" + os.path.normcase(settings.index_share)
    folder = Path(settings.library_dir) / f"nas-{role}-{hashlib.sha256(key.encode()).hexdigest()[:16]}"
    folder.mkdir(parents=True)
    (folder / "library.db").touch()
    assert settings.active_dir == folder


def test_mutations_are_atomic(client, album, monkeypatch):
    db = runtime.db
    x, y = album[-2:]
    db.execute("UPDATE faces SET person_id=NULL,assignment_source='unassigned',cluster_id=8 WHERE id='three'")
    monkeypatch.setattr(people, "trigger_learning", lambda *args, **kwargs: {})
    record = db.record_op_in
    tables = ["persons", "faces", "face_feedback", "sync_ops", "person_merges", "tombstones"]

    def snapshot():
        return [db.fetchall(f"SELECT * FROM {table} ORDER BY rowid") for table in tables]

    def abort(conn, **kwargs):
        assert conn.in_transaction
        record(conn, **kwargs)
        raise RuntimeError("rollback probe")

    for operation, mutate in [
        ("person.update", lambda: people.update_person(x, people.PersonPatch(name="Anna"))),
        ("person.set_cover", lambda: people.set_person_cover(x, people.PinCoverRequest(face_id="one"))),
        ("face.assign", lambda: people.assign_face("one", people.AssignFaceRequest(person_id=y))),
        ("face.reject", lambda: people.reject_face("one")),
        ("face.set_background", lambda: people.toggle_face_background("one")),
        ("cluster.name", lambda: people.name_cluster(8, people.NameClusterRequest(name="Anna", reviewed_face_ids=["three"]))),
        ("face.batch_action", lambda: people.batch_face_action(people.BatchFaceActionRequest(
            action="background", items=[people.BatchFaceItem(face_id="two")]))),
        ("person.merge", lambda: people.merge_persons(x, people.MergeRequest(source_person_id=y))),
        ("person.delete", lambda: people.delete_person(x)),
    ]:
        before = snapshot()
        monkeypatch.setattr(db, "record_op_in", abort)
        with pytest.raises(RuntimeError, match="rollback probe"):
            mutate()
        assert snapshot() == before
        monkeypatch.setattr(db, "record_op_in", record)
        mutate()
        row = db.fetchone("SELECT * FROM sync_ops ORDER BY local_seq DESC LIMIT 1")
        assert row["operation"] == operation
        payload = json.loads(row["payload_json"])
        if operation == "cluster.name":
            assert payload["assigned_face_ids"] == ["three"] and "cluster_id" not in payload
        if operation == "face.set_background":
            assert payload == {"is_background": True}
        if operation == "face.batch_action":
            assert payload["items"][0]["is_background"] is True
        if operation == "person.update":
            assert json.loads(row["before_json"])["name"] == "Alice"
    assert db.pending_ops_count() == 9
    assert db.fetchone("SELECT source_person_id FROM person_merges")["source_person_id"] == y
    # Both the merged source and the deleted target must be tombstoned, in any order.
    assert {r["entity_id"] for r in db.fetchall("SELECT entity_id FROM tombstones WHERE entity_type='person'")} == {x, y}


def test_media_order(client, tmp_path):
    db = runtime.db
    store = MediaStore(db, str(tmp_path))
    key, rel = "thumb-example", "cache/thumbs/example.webp"
    local, blob, remote = [b"RIFF1234WEBP" + bytes([i]) for i in range(3)]
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / (key + ".webp")).write_bytes(remote)
    db.execute("INSERT INTO catalog_media(key,data) VALUES (?,?)", (key, blob))
    path = store.put_local(rel, local)
    assert store.read_bytes(key, rel) == local
    path.unlink()
    assert store.read_bytes(key, rel) == blob
    db.execute("DELETE FROM catalog_media")
    assert store.read_bytes(key, rel) == remote == path.read_bytes()


def test_token(client, monkeypatch):
    monkeypatch.setenv("NAS_CATALOG_DESKTOP_TOKEN", "secret")
    monkeypatch.delenv("NAS_CATALOG_DESKTOP", raising=False)
    url = "/api/system/status"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"X-Desktop-Token": "wrong"}).status_code == 403
    headers = {"X-Desktop-Token": "secret"}
    assert client.get(url, headers=headers).status_code == 200
    assert client.post("/api/system/shutdown", headers=headers).status_code == 403


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object")
def test_supervisor(tmp_path):
    root = Path(__file__).resolve().parents[2]
    token = secrets.token_hex(32)
    env = dict(os.environ, NAS_CATALOG_CONFIG=str(tmp_path / "config.json"), NAS_CATALOG_PORT="0")
    args = [root / "desktop/supervisor/BackendHost.exe", "--parent-pid", str(os.getpid()),
            "--cwd", root, "--", sys.executable, "-B", "-X", "utf8", "scripts/desktop_backend.py",
            "--desktop-token-stdin"]
    with subprocess.Popen(args, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf8") as host, ThreadPoolExecutor(1) as pool:
        try:
            host.stdin.write(token + "\n")
            host.stdin.flush()
            ready = json.loads(pool.submit(host.stdout.readline).result(timeout=30))
            assert ready["ready"] and ready["port"]
            base = f"http://127.0.0.1:{ready['port']}/api/system/"
            headers = {"X-Desktop-Token": token}
            with urlopen(Request(base + "info", headers=headers), timeout=15) as response:
                assert json.load(response)["desktop_mode"]
            kernel = ctypes.windll.kernel32
            kernel.OpenProcess.restype = ctypes.c_void_p
            process = ctypes.c_void_p(kernel.OpenProcess(0x101000, False, ready["pid"]))
            assert process.value
            try:
                with urlopen(Request(base + "shutdown", method="POST", headers=headers), timeout=5) as response:
                    assert json.load(response)["ok"]
                host.stdin.close()
                assert host.wait(timeout=5) == 0
                assert kernel.WaitForSingleObject(process, 1000) == 0
                code = ctypes.c_ulong()
                assert kernel.GetExitCodeProcess(process, ctypes.byref(code)) and code.value == 0
            finally:
                kernel.CloseHandle(process)
        finally:
            if host.poll() is None:
                host.kill()


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object")
@pytest.mark.parametrize("code", [0, 1, 42])
def test_supervisor_propagates_exit_codes(code):
    root = Path(__file__).resolve().parents[2]
    exe = root / "desktop/supervisor/BackendHost.exe"
    res = subprocess.run(
        [exe, "--parent-pid", str(os.getpid()), "--cwd", root, "--",
         sys.executable, "-c", f"import sys; sys.exit({code})"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == code, res.stderr


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object")
def test_supervisor_kills_child_when_parent_exits_abruptly():
    root = Path(__file__).resolve().parents[2]
    exe = root / "desktop/supervisor/BackendHost.exe"
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p

    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    host = None
    child_handle = None
    try:
        host = subprocess.Popen(
            [exe, "--parent-pid", str(parent.pid), "--cwd", root, "--",
             sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(60)"],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf8",
        )
        with ThreadPoolExecutor(1) as pool:
            line = pool.submit(host.stdout.readline).result(timeout=15).strip()
        assert line.isdigit(), f"unexpected child pid output: {line!r}"
        child_pid = int(line)
        child_handle = ctypes.c_void_p(kernel.OpenProcess(0x101000, False, child_pid))
        assert child_handle.value
        # Child must still be running before parent dies (WAIT_TIMEOUT = 258).
        assert kernel.WaitForSingleObject(child_handle, 0) == 258

        # Abruptly kill the watched parent process.
        parent.kill()
        parent.wait(timeout=5)

        # BackendHost gives a 1.5s grace period then kills the Job Object tree and exits.
        assert host.wait(timeout=8) == 0
        assert kernel.WaitForSingleObject(child_handle, 3000) == 0
    finally:
        if child_handle and child_handle.value:
            kernel.CloseHandle(child_handle)
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        if host is not None and host.poll() is None:
            host.kill()
            host.wait(timeout=5)


def test_desktop_backend_reports_corrupted_config(tmp_path):
    root = Path(__file__).resolve().parents[2]
    bad_cfg = tmp_path / "config.json"
    bad_cfg.write_text("{not valid json", encoding="utf-8")
    token = secrets.token_hex(32)
    env = dict(os.environ, NAS_CATALOG_CONFIG=str(bad_cfg), NAS_CATALOG_PORT="0")
    res = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "scripts/desktop_backend.py", "--desktop-token-stdin"],
        cwd=root,
        env=env,
        input=token + "\n",
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=30,
    )
    assert res.returncode == 1, res.stderr
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    assert lines, f"expected JSON error line on stdout, stderr={res.stderr!r}"
    payload = json.loads(lines[-1])
    assert payload["ready"] is False
    assert payload.get("error") and "无法读取配置" in payload["error"]
    assert "Traceback" in res.stderr or "ValueError" in res.stderr
