"""Run the image search API against 10,000 distinct synthetic WebPs on each role."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter

import cv2
import numpy as np
from fastapi.testclient import TestClient


def picture(i):
    rng = np.random.default_rng(141 + i)
    image = cv2.resize(rng.integers(10, 235, (35, 52, 3), np.uint8), (420, 280))
    cv2.putText(image, str(i), (40, 160), 0, 2, (235, 235, 235), 4)
    return image


def run(tmp):
    os.environ["NAS_CATALOG_CONFIG"] = str(tmp / "test.json")
    os.environ.pop("NAS_CATALOG_READER", None)
    os.environ.pop("AUTOSELECTZP_READER", None)
    (tmp / "test.json").write_text(json.dumps(dict(library_dir=str(tmp / "cache"))))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.main import app
    from app.runtime import runtime
    from app.services import visual_search as vs
    from app.config import config_manager

    bgr = picture(1)
    vs.signature(bgr)
    started = perf_counter()
    for _ in range(500):
        vs.signature(bgr)
    print(f"signature {(perf_counter()-started)*2:.3f} ms", flush=True)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        publisher = runtime.db
        assert publisher.library_dir.is_relative_to(tmp)
        def generate(i):
            bgr = picture(i)
            rel = f"cache/thumbs/{i}.webp"
            path = publisher.library_dir / rel
            path.write_bytes(cv2.imencode(".webp", bgr, [cv2.IMWRITE_WEBP_QUALITY, 84])[1].tobytes())
            return str(i), rel, vs.signature(bgr)

        try:
            with ThreadPoolExecutor(6) as pool:
                samples = list(pool.map(generate, range(10000)))
            for role in ("publisher", "reader"):
                config_manager.update({"catalog_role": role})
                db = runtime.db
                assert db.library_dir.is_relative_to(tmp)
                with db._lock, db._conn as conn:
                    for pid, rel, features in samples:
                        conn.execute("INSERT INTO photos(id,file_name,created_at,thumb_rel_path) VALUES (?,?,?,?)",
                                     (pid, pid+".jpg", "t", rel))
                        path = publisher.library_dir / rel
                        if role == "publisher":
                            stamp = vs._stamp(rel, path.stat())
                        else:
                            row = conn.execute("INSERT INTO catalog_media(key,data) VALUES (?,?)",
                                               ("thumb-"+pid, path.read_bytes()))
                            stamp = f"{vs.VERSION}blob:{row.lastrowid}:{rel}"
                        conn.execute("INSERT INTO photo_visual_sigs VALUES (?,?,?,?,?)", (pid, stamp, *features))
                timings = []
                for i in (50, 142, 997, 1813, 2659, 3819, 6902, 9999):
                    query = cv2.imencode(".jpg", picture(i), [cv2.IMWRITE_JPEG_QUALITY, 38])[1].tobytes()
                    start = perf_counter()
                    response = client.post("/api/photos/similar", files={"file": ("input.jpg", query)})
                    res = response.raise_for_status().json()
                    timings.append(round((perf_counter()-start)*1000, 1))
                    assert res["indexed_count"] == 10000 and res["items"][0]["id"] == str(i)
                print(role, "10k warm median", median(timings[1:]), "ms including HTTP", timings, flush=True)
        finally:
            runtime.db.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="npc-visual-") as d:
        run(Path(d))
