"""Incremental unknown grouping and progress during continuous user feedback."""
from threading import Event

import numpy as np
import pytest

from app.config import config_manager
from app.runtime import runtime
from app.services import face_learning, incremental_groups
from app.services.face_learning import ActiveFaceLearner, BackgroundFaceLearner
from test_catalog import client
from test_people_perf import face, seed


def learn(**kwargs):
    return ActiveFaceLearner(runtime.db, config_manager.settings).retrain_and_reclassify(**kwargs)


def groups():
    return {r["id"]: r["cluster_id"] for r in runtime.db.fetchall("SELECT id, cluster_id FROM faces")}


def test_three_imports_keep_first_unknown_group(client):
    v = np.eye(1, 512, dtype=np.float32)[0]
    for i in range(3):
        seed(f"photo{i}", face(f"face{i}", embedding=v))
        result = learn()
        assert result["changed_faces"] == 1
        assert result["unassigned_clusters"] == 1
        assert set(groups().values()) == {1}
    assert learn()["changed_faces"] == 0


@pytest.mark.parametrize("reason", ["cooccurring", "rejected", "ambiguous", "archived"])
def test_do_not_attach_conflicting_unknowns(client, reason):
    v = np.array([1, 0], dtype=np.float32)
    a, b = face("a", 42, embedding=v), face("b", embedding=v)
    if reason == "cooccurring":
        seed("p", a, b)
    else:
        seed("p", a)
        seed("q", b)
        if reason == "rejected":
            runtime.db.execute("INSERT INTO cluster_rejections VALUES ('a','b','')")
        elif reason == "ambiguous":
            seed("r", face("c", 41, embedding=v))
        elif reason == "archived":
            runtime.db.update_photo_fields("p", {"archived": 1})
    assert learn()["changed_faces"] == 1
    assert groups()["a"] == 42
    assert groups()["b"] == 43
    if reason in ("cooccurring", "rejected"):
        learn(recluster_all=True)
        assert groups()["a"] != groups()["b"]


def test_incremental_shortlist_keeps_identical_embeddings(client, monkeypatch):
    # Force the large-catalog code path with a modest synthetic sample.
    monkeypatch.setattr(incremental_groups, "_EXACT_PAIRS", 0)
    for i, v in enumerate(np.eye(135, 512, dtype=np.float32)):
        seed(f"old{i}", face(f"a{i}", 900 + i, embedding=v))
        seed(f"new{i}", face(f"b{i}", embedding=v))
    assert learn()["changed_faces"] == 135
    after = groups()
    for i in range(135):
        assert after[f"a{i}"] == after[f"b{i}"] == 900 + i


@pytest.mark.parametrize("edited", ["old", "incoming"])
def test_writeback_respects_user_edits_after_scoring(client, monkeypatch, edited):
    v = np.array([1, 0], dtype=np.float32)
    seed("p", face("old", 42, embedding=v))
    seed("q", face("incoming", embedding=v))
    original = face_learning.assign_groups

    def edit(*args, **kwargs):
        result = original(*args, **kwargs)
        runtime.db.execute("UPDATE faces SET cluster_id=51 WHERE id=?", (edited,))
        return result

    monkeypatch.setattr(face_learning, "assign_groups", edit)
    assert learn()["changed_faces"] == 0
    assert groups()[edited] == 51
    if edited == "old":
        assert groups()["incoming"] is None


def test_continuous_feedback_finishes_and_coalesces_one_followup(client, monkeypatch):
    db = runtime.db
    worker = BackgroundFaceLearner()
    entered, release = Event(), Event()
    calls = []

    def train(self, *, cancel_ev, recluster_all):
        calls.append((cancel_ev, recluster_all))
        entered.set()
        assert release.wait(5)
        return {"pass": len(calls)}

    monkeypatch.setattr(ActiveFaceLearner, "retrain_and_reclassify", train)
    monkeypatch.setattr(worker, "_MAX_WAIT_S", 0.05)
    worker.schedule(db, config_manager.settings, debounce_s=0)
    try:
        assert entered.wait(3)
        for k in range(20):
            status = worker.schedule(db, config_manager.settings, debounce_s=100, recluster_all=k == 5)
            assert status["running"] and status["queued"]
        assert not calls[0][0].is_set()
    finally:
        release.set()
        assert worker.wait_idle(3)
    assert [full for _, full in calls] == [False, True]
    assert worker.status(db.library_dir)["last_result"] == {"pass": 2}


def test_explicit_cancel_still_interrupts_learning(client, monkeypatch):
    worker = BackgroundFaceLearner()
    entered, stopped = Event(), Event()

    def train(self, *, cancel_ev, recluster_all):
        entered.set()
        if cancel_ev.wait(3):
            stopped.set()
        return {"cancelled": True}

    monkeypatch.setattr(ActiveFaceLearner, "retrain_and_reclassify", train)
    worker.schedule(runtime.db, config_manager.settings, debounce_s=0)
    assert entered.wait(3)
    worker.schedule(runtime.db, config_manager.settings)
    assert worker.stop_for(runtime.db.library_dir, timeout=3)
    assert stopped.is_set()
    assert worker.wait_idle(1)


def test_rep_cache_avoids_random_face_seeks_during_incremental_assign(client, monkeypatch):
    v1 = np.eye(1, 512, 0, dtype=np.float32)[0]
    v2 = np.eye(1, 512, 1, dtype=np.float32)[0]
    seed("p1", face("old1", 10, score=0.9, embedding=v1))
    seed("p2", face("old2", 20, score=0.8, embedding=v2))
    seed("p3", face("new1", embedding=v1))
    seed("p4", face("new2", embedding=v2))

    monkeypatch.setattr(
        incremental_groups,
        "_representatives",
        lambda *a, **kw: pytest.fail("rep_cache should avoid extra _representatives DB seeks!"),
    )
    res = learn()
    assert res["changed_faces"] == 2
    g = groups()
    assert g["new1"] == 10 and g["new2"] == 20


def test_retrain_gracefully_skips_when_sklearn_missing(client, monkeypatch):
    import builtins

    v = np.eye(1, 512, 0, dtype=np.float32)[0]
    p = runtime.db.get_or_create_person("张老师")
    seed("p1", face("f1", embedding=v, person_id=p["id"], assignment_source="manual"))
    runtime.db.execute("UPDATE persons SET cover_face_id=NULL WHERE id=?", (p["id"],))

    monkeypatch.setattr(face_learning, "_KMeans", None)
    monkeypatch.setattr(face_learning, "_LogisticRegression", None)
    monkeypatch.setattr(face_learning, "_AgglomerativeClustering", None)
    real_import = builtins.__import__

    def block_sklearn(name, *args, **kwargs):
        if name == "sklearn" or name.startswith("sklearn."):
            raise ImportError("No module named 'sklearn'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_sklearn)
    res = learn()
    assert res["classifier_active"] is False
    assert res["skipped"] == "no_sklearn"
    assert runtime.db.fetchone("SELECT cover_face_id FROM persons WHERE id=?", (p["id"],))["cover_face_id"] == "f1"


def test_stop_for_interrupts_run_exclusive_with_unnormalized_path(client, monkeypatch):
    from threading import Thread

    worker = BackgroundFaceLearner()
    entered, stopped = Event(), Event()
    out: dict = {}

    def slow_train(self, *, cancel_ev, recluster_all):
        entered.set()
        if cancel_ev.wait(3):
            stopped.set()
        return {"cancelled": True, "changed_faces": 0}

    monkeypatch.setattr(ActiveFaceLearner, "retrain_and_reclassify", slow_train)
    t = Thread(target=lambda: out.update(worker.run_exclusive(runtime.db, config_manager.settings)), daemon=True)
    t.start()
    assert entered.wait(3)
    # Pass an unnormalized equivalent path (with ..) to verify .resolve() normalization everywhere.
    unnorm = runtime.db.library_dir / "sub" / ".."
    assert worker.stop_for(unnorm, timeout=3)
    t.join(timeout=3)
    assert stopped.is_set()
    assert out.get("cancelled") is True
