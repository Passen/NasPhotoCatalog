"""Offline NAS workload. Run in a fresh interpreter. Real file I/O, synthetic JPEGs and identities."""
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter, sleep

import cv2
import numpy as np


def run(tmp):
    root = tmp / "photos"
    cfg = tmp / "test.json"
    cfg.write_text(json.dumps(dict(library_dir=str(tmp/"cache"), catalog_role="publisher",
                                   photo_root=str(root), index_share=str(tmp/"share"))))
    os.environ["NAS_CATALOG_CONFIG"] = str(cfg)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.config import config_manager
    from app.runtime import runtime
    from app.models import ImportRequest
    from app.routers.photos import start_import_folder, list_photos
    from app.routers.people import list_people
    from app.services.jobs import job_manager
    from app.services.face_learning import ActiveFaceLearner
    from app.services import catalog
    from app.database import Database

    settings = config_manager.settings
    assert settings.active_dir.parent == tmp/"cache" and Path(settings.photo_root) == root
    db = runtime.db

    def timed(name, func, repeats=1):
        times = []
        for _ in range(repeats):
            start = perf_counter()
            result = func()
            times.append((perf_counter() - start)*1000)
        print(f"{name}: {median(times):.1f} ms (n={repeats})", flush=True)
        return result

    def scan():
        job = start_import_folder(ImportRequest(folder_path=str(root), run_face_scan=False))
        while (state := job_manager.get(job["id"])).status in ("queued", "running"):
            sleep(.005)
        assert state.status == "done" and not state.result["failed"], state
        return state.result

    try:
        rng = np.random.default_rng(508)
        jpg = cv2.imencode(".jpg", rng.integers(40,200,(48,64,3),dtype=np.uint8))[1].tobytes()
        for i in range(10000):
            dest = root/f"event{i//100:03}"
            if not i % 100:
                dest.mkdir(parents=True)
            (dest/f"{i:05}.jpg").write_bytes(jpg+i.to_bytes(4,"big"))
        assert timed("10k JPEG index and WebP, no detector",scan)["imported"] == 10000
        reads = []
        db._conn.set_trace_callback(lambda sql: reads.append(sql) if sql.strip().startswith("SELECT") else None)
        again = timed("unchanged inventory",scan)
        db._conn.set_trace_callback(None)
        print("unchanged scan SELECTs",len(reads),flush=True)
        assert again["skipped"] == 10000 and not again["archived"] and len(reads) < 20
        (root/"event000"/"00001.jpg").write_bytes(jpg+b"replacement")
        (root/"event000"/"00002.jpg").rename(root/"event000"/"renamed.jpg")
        (root/"event000"/"00003.jpg").unlink()
        (root/"event001"/"new.jpg").write_bytes(jpg+b"new")
        delta = timed("replace, rename, remove and add one each",scan)
        assert (delta["imported"], delta["skipped"], delta["archived"]) == (2,9998,1), delta
        items = db.fetchall("SELECT id,batch_name FROM visible_photos ORDER BY batch_name,file_name")
        assert len(items)==10000
        truth = {}
        seeds = {}
        def faces():
            for i, row in enumerate(items):
                for j in range(1 + (i % 2 == 0)):
                    label = (i + j*7) % 100
                    fid = f"face{i}_{j}"
                    vec = rng.normal(0,.012,512).astype(np.float32)
                    vec[label] += 1
                    expected = f"p{label:02}" if label<80 else None
                    manual = bool(expected and seeds.get(expected,0) < 2)
                    if manual:
                        seeds[expected] = seeds.get(expected,0) + 1
                    truth[fid] = expected
                    yield fid,row["id"],vec.tobytes(),expected if manual else None,"manual" if manual else "unassigned"
        with db._conn as conn:
            conn.executemany("INSERT INTO persons(id,name,created_at) VALUES(?,?,'t')",
                             [(f"p{i:02}", f"Teacher{i:02}") for i in range(80)])
            conn.executemany("""INSERT INTO faces(id,photo_id,x,y,w,h,embedding,embedding_dim,person_id,assignment_source)
                              VALUES (?,?,.1,.2,.1,.2,?,512,?,?)""",faces())
            conn.execute("UPDATE photos SET scanned=1 WHERE archived=0")
        learner = ActiveFaceLearner(db, settings)
        stats = timed("15k synthetic vectors, cold classification",learner.retrain_and_reclassify)
        wrong = sum(r["person_id"] != truth[r["id"]] for r in db.fetchall("SELECT id,person_id FROM visible_faces"))
        print("synthetic mismatches",wrong,"stats",stats,flush=True)
        assert not wrong and stats["unassigned_clusters"] == 20
        changes = timed("repeat classification",learner.retrain_and_reclassify)["changed_faces"]
        print("repeat changed face rows",changes,flush=True)
        assert not changes
        for label, filters, count in [("person",dict(person_ids="p00"),100),
                                      ("intersection",dict(person_ids="p00,p07"),100),
                                      ("two names",dict(q="Teacher00 + Teacher07"),100),
                                      ("folder and intersection",dict(folder="event001",person_ids="p00,p07"),1)]:
            response = timed(label,lambda:list_photos(limit=60,offset=0,**filters),5)
            assert response["total"] == count, (label,response["total"])
        assert len(timed("people wall",list_people,3)["persons"]) == 80
        if "--sync" in sys.argv:
            timed("publish v2",lambda:catalog.publish(db, settings))
            reader = settings.model_copy(update={"catalog_role":"reader"})
            replica = Database(reader.active_dir)
            try:
                sync = lambda:catalog.sync(replica,reader)
                assert timed("reader sync",sync)["downloaded_media_count"] == 10000
                assert timed("repeat sync",sync)["unchanged"]
                db.execute("UPDATE persons SET name='Renamed' WHERE id='p00'")
                assert timed("rename publish",lambda:catalog.publish(db,settings))["new_media_count"] == 0
                assert timed("rename sync",sync)["downloaded_media_count"] == 0
            finally:
                replica.close()
    finally:
        db.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="npc-scale-") as folder:
        run(Path(folder))
