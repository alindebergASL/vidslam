"""Studio: a result's own name, and the bin ("Keep this one" puts a stack's
other versions there)."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from .test_image_ops import _avatar, _picture

JOBS = "/api/studio/jobs"


def _ids(client, **params) -> list[int]:
    r = client.get(JOBS, params=params)
    assert r.status_code == 200, r.text
    return [j["id"] for j in r.json()]


def _bin(client, ids, binned=True) -> dict:
    r = client.post(f"{JOBS}/bulk-bin", json={"ids": ids, "binned": binned})
    assert r.status_code == 200, r.text
    return r.json()


def _folders(client) -> dict:
    return client.get("/api/studio/folders").json()


def test_a_name_is_kept_found_and_taken_off(auth_client):
    aid = _avatar(auth_client)
    a, b = _picture(auth_client, aid), _picture(auth_client, aid)
    assert a["name"] == ""
    r = auth_client.patch(f"{JOBS}/{a['id']}", json={"name": "  Maya \n thumbnail  final "})
    assert r.status_code == 200 and r.json()["name"] == "Maya thumbnail final"
    assert (r.json()["prompt"], r.json()["label"]) == (a["prompt"], a["label"])  # the words and tag stay
    assert _ids(auth_client, q="thumbnail FINAL") == [a["id"]]
    assert set(_ids(auth_client, q=a["prompt"])) == {a["id"], b["id"]}  # still found by its words
    # Run again: a new picture, without the name.
    again = auth_client.post(f"{JOBS}/{a['id']}/retry").json()
    assert again["name"] == ""
    assert auth_client.patch(f"{JOBS}/{a['id']}", json={"favorite": True}).json()["name"] == "Maya thumbnail final"
    assert auth_client.patch(f"{JOBS}/{a['id']}", json={"name": ""}).json()["name"] == ""
    assert auth_client.patch(f"{JOBS}/{a['id']}", json={"name": "x" * 81}).status_code == 422


def test_the_bin_hides_and_gives_back(auth_client):
    aid = _avatar(auth_client)
    keep, x, y = (_picture(auth_client, aid)["id"] for _ in range(3))
    folder = auth_client.post("/api/studio/folders", json={"name": "Lake"}).json()["id"]
    auth_client.post(f"{JOBS}/bulk-move", json={"ids": [keep, x], "folder_id": folder})
    before = auth_client.get(f"{JOBS}/{x}").json()

    assert _bin(auth_client, [x, y, 999999]) == {"changed": [x, y], "missing": [999999]}
    assert _bin(auth_client, [x]) == {"changed": [], "missing": [x]}  # there already
    assert _ids(auth_client) == _ids(auth_client, folder_id=folder) == [keep]
    assert _ids(auth_client, binned=True) == [y, x]
    assert set(_ids(auth_client, ids=f"{x},{keep}")) == {x, keep}  # asked for by id: found
    now = _folders(auth_client)
    assert (now["everything"], now["binned"], now["bin_days"], now["folders"][0]["count"]) == (1, 2, 30, 1)
    assert auth_client.get(f"{JOBS}/{x}/preview").status_code == 200  # its file is still there

    assert _bin(auth_client, [x, y], binned=False)["changed"] == [x, y]
    after = auth_client.get(f"{JOBS}/{x}").json()
    assert after == before  # as it was, its folder included
    assert _folders(auth_client)["binned"] == 0 and _ids(auth_client, binned=True) == []


def test_only_finished_results_go_in(auth_client):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job

    with SessionLocal() as db:
        rows = [Job(owner_kind="none", owner_id=0, prompt="x", status=s)
                for s in ("pending", "submitted", "polling", "failed", "completed")]
        db.add_all(rows)
        db.commit()
        ids = [r.id for r in rows]
    assert _bin(auth_client, ids) == {"changed": ids[3:], "missing": ids[:3]}


def test_starred_and_named_results_stay_out_and_are_never_purged(auth_client):
    from app.api.studio import BIN_DAYS, purge_bin
    from app.db import SessionLocal

    aid = _avatar(auth_client)
    star, named, a, b, c = (_picture(auth_client, aid)["id"] for _ in range(5))
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": True})
    auth_client.patch(f"{JOBS}/{named}", json={"name": "Final"})
    assert _bin(auth_client, [star, named, a, b, c]) == {"changed": [a, b, c], "missing": [star, named]}
    # Picked out while in the bin: kept when it is emptied.
    auth_client.patch(f"{JOBS}/{a}", json={"favorite": True})
    auth_client.patch(f"{JOBS}/{b}", json={"name": "Maybe"})
    with SessionLocal() as db:
        assert purge_bin(db, datetime.utcnow() + timedelta(days=BIN_DAYS + 1)) == 1
    assert _ids(auth_client, binned=True) == [b, a]
    assert _bin(auth_client, [a, b], binned=False)["changed"] == [a, b]  # and can always come back


def test_emptying_the_bin_and_event_pruning_do_not_hold_each_other_up(auth_client, monkeypatch):
    from app.api import studio
    from app.services import events, sweepers

    def broken(*a, **k):
        raise RuntimeError("no")

    monkeypatch.setattr(sweepers, "_last_prune", 0.0)
    monkeypatch.setattr(events, "prune", broken)
    assert sweepers.run_once()["emptied_from_bin"] == 0
    monkeypatch.undo()
    monkeypatch.setattr(sweepers, "_last_prune", 0.0)
    monkeypatch.setattr(studio, "purge_bin", broken)
    assert "pruned_reference_copies" in sweepers.run_once()


def test_the_bin_is_emptied_after_its_days(auth_client):
    from app.api.studio import BIN_DAYS, purge_bin
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job
    from app.models import VideoProject, VideoShot

    aid = _avatar(auth_client)
    old, recent, used, out = (_picture(auth_client, aid) for _ in range(4))
    _bin(auth_client, [old["id"], recent["id"], used["id"]])
    now = datetime.utcnow()
    with SessionLocal() as db:
        long_ago = now - timedelta(days=BIN_DAYS, minutes=1)
        db.query(Job).filter(Job.id.in_([old["id"], used["id"]])).update({Job.binned_at: long_ago})
        db.add(VideoProject(id=900, title="Film"))
        db.add(VideoShot(project_id=900, prompt="a lake", first_frame_job_id=used["id"]))
        db.commit()
        assert purge_bin(db, now) == 1
        assert purge_bin(db, now) == 0
    assert auth_client.get(f"{JOBS}/{old['id']}").status_code == 404 and not Path(old["result_path"]).exists()
    # Not old enough, or a storyboard shot starts from it: still there.
    assert _ids(auth_client, binned=True) == [used["id"], recent["id"]]
    assert _ids(auth_client) == [out["id"]] and Path(used["result_path"]).exists()


def test_migration_0017_adds_both_and_goes_back(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import inspect, text

    from app import config
    from app import db as dbmod

    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    dbmod.reset_engine(url)
    cfg = dbmod._alembic_config()
    command.upgrade(cfg, "0016")
    with dbmod.engine.begin() as conn:
        cols = {c["name"]: c for c in inspect(conn).get_columns("asset_generation_jobs")}
        assert not {"name", "binned_at"} & set(cols)
        need = [n for n, c in cols.items() if not c["nullable"] and c["default"] is None and n != "id"]
        values = {n: "2026-12-01 00:00:00" if n.endswith("_at") else 0 if n in ("owner_id",) else 5.0
                  if n == "duration_seconds" else "x" for n in need}
        conn.execute(text(f"INSERT INTO asset_generation_jobs ({', '.join(need)}) "
                          f"VALUES ({', '.join(':' + n for n in need)})"), values)
    command.upgrade(cfg, "head")
    with dbmod.engine.begin() as conn:
        assert conn.execute(text("SELECT name, binned_at FROM asset_generation_jobs")).all() == [("", None)]
    command.downgrade(cfg, "0016")
    with dbmod.engine.begin() as conn:
        assert not {"name", "binned_at"} & {c["name"] for c in inspect(conn).get_columns("asset_generation_jobs")}
        assert conn.execute(text("SELECT count(*) FROM asset_generation_jobs")).scalar() == 1
