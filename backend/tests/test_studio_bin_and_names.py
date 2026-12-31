"""Studio: a result's own name, and the bin ("Keep this one" puts a stack's
other versions there)."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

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


def _set_binned(ids, at) -> None:
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job

    with SessionLocal() as db:
        db.query(Job).filter(Job.id.in_(ids)).update({Job.binned_at: at}, synchronize_session=False)
        db.commit()


def _purge(days: float = 31) -> int:
    from app.api.studio import purge_bin
    from app.db import SessionLocal

    with SessionLocal() as db:
        return purge_bin(db, datetime.utcnow() + timedelta(days=days))


def test_starred_and_named_results_stay_out_and_are_never_purged(auth_client):
    aid = _avatar(auth_client)
    star, named, a = (_picture(auth_client, aid)["id"] for _ in range(3))
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": True})
    auth_client.patch(f"{JOBS}/{named}", json={"name": "Final"})
    assert _bin(auth_client, [star, named, a]) == {"changed": [a], "missing": [star, named]}
    # However they got in: the emptying leaves them.
    _set_binned([star, named], datetime.utcnow())
    assert _purge() == 1
    assert _ids(auth_client, binned=True) == [named, star]


def test_choosing_a_result_takes_it_out_of_the_bin(auth_client):
    aid = _avatar(auth_client)
    folder = auth_client.post("/api/studio/folders", json={"name": "Lake"}).json()["id"]
    picks = [_picture(auth_client, aid)["id"] for _ in range(6)]
    star, stars, name, move, keep, save = picks
    assert _bin(auth_client, picks)["changed"] == picks
    # Neither of these chooses anything.
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": False, "name": ""})
    auth_client.post(f"{JOBS}/bulk-move", json={"ids": picks, "folder_id": None})
    auth_client.post(f"{JOBS}/bulk-assign", json={"ids": picks, "for_kind": "none", "for_id": 0})
    assert len(_ids(auth_client, binned=True)) == 6

    assert auth_client.patch(f"{JOBS}/{star}", json={"favorite": True}).json()["binned_at"] is None
    auth_client.post(f"{JOBS}/bulk-favorite", json={"ids": [stars], "favorite": True})
    assert auth_client.patch(f"{JOBS}/{name}", json={"name": "Final"}).json()["binned_at"] is None
    auth_client.post(f"{JOBS}/bulk-move", json={"ids": [move], "folder_id": folder})
    auth_client.post(f"{JOBS}/bulk-assign", json={"ids": [keep], "for_kind": "avatar", "for_id": aid})
    assert auth_client.post(f"{JOBS}/{save}/save", json={}).status_code == 200
    assert _ids(auth_client, binned=True) == [] and set(_ids(auth_client)) == set(picks)


def test_the_kept_version_is_never_the_one_that_goes(auth_client):
    aid = _avatar(auth_client)
    a, b, c = (_picture(auth_client, aid)["id"] for _ in range(3))

    def keep(kept, others, status=200):
        r = auth_client.post(f"{JOBS}/bulk-bin", json={"ids": others, "binned": True, "keep": kept})
        assert r.status_code == status, r.text
        return r.json()

    assert keep(a, [b, c])["changed"] == [b, c]
    # Another device still shows all three, and keeps another one.
    assert keep(b, [a, c]) == {"changed": [a], "missing": [c]}
    assert _ids(auth_client) == [b] and _ids(auth_client, binned=True) == [c, a]
    # The kept one is gone: the others stay where they are.
    assert _bin(auth_client, [a, c], binned=False)["changed"] == [a, c]
    auth_client.delete(f"{JOBS}/{b}")
    assert "nothing was put in the bin" in keep(b, [a, c], 409)["detail"]
    assert set(_ids(auth_client)) == {a, c}
    keep(a, [a, c], 422)
    assert auth_client.post(f"{JOBS}/bulk-bin", json={"ids": [c], "binned": False, "keep": a}).status_code == 422


def test_what_a_story_or_a_shot_uses_stays_and_its_days_start_after_that(auth_client):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job
    from app.models import VideoProject, VideoShot

    aid = _avatar(auth_client)
    shot, story, free = (_picture(auth_client, aid)["id"] for _ in range(3))
    _bin(auth_client, [shot, story, free])
    with SessionLocal() as db:
        db.add(VideoProject(id=900, title="Film"))
        db.add(VideoProject(id=901, title="Story", story_config_json={"pictures": [
            {"chapter": 0, "kind": "studio", "id": story, "file": "a.png"},
            {"chapter": 1, "kind": "cast", "id": free, "file": "b.png"}]}))  # a Cast picture with that number
        db.add(VideoProject(id=902, title="Odd", story_config_json={"pictures": None}))
        db.add(VideoShot(project_id=900, prompt="a lake", first_frame_job_id=shot))
        db.commit()
    assert _purge(31) == 1
    assert _ids(auth_client, binned=True) == [story, shot]
    # No longer used the day after: 30 days from then, not at once.
    with SessionLocal() as db:
        db.query(VideoShot).update({VideoShot.first_frame_job_id: None})
        db.query(VideoProject).filter(VideoProject.id == 901).update({VideoProject.story_config_json: None})
        db.commit()
    assert _purge(32) == 0
    assert _purge(60) == 0
    assert _purge(62) == 2
    with SessionLocal() as db:
        assert {j.status for j in db.query(Job).filter(Job.id.in_([shot, story, free]))} == {"deleted"}


def test_the_bin_is_emptied_a_few_at_a_time(auth_client, monkeypatch):
    from app.api import studio

    aid = _avatar(auth_client)
    ids = [_picture(auth_client, aid)["id"] for _ in range(5)]
    _bin(auth_client, ids)
    monkeypatch.setattr(studio, "_PURGE_BATCH", 2)
    sizes: list[int] = []
    real = studio._remove_files
    monkeypatch.setattr(studio, "_remove_files", lambda db, files: (sizes.append(len(files)), real(db, files)))
    assert _purge() == 5
    assert sizes == [2, 2, 1] and _ids(auth_client, binned=True) == []


def test_what_someone_is_changing_right_now_is_not_deleted(auth_client):
    """Put back (or starred, or chosen) while the bin is being emptied."""
    from app.db import SessionLocal, engine
    from app.models import AssetGenerationJob as Job
    from app.services import studio_bin

    if engine.dialect.name != "postgresql":
        pytest.skip("rows are only locked by PostgreSQL")
    aid = _avatar(auth_client)
    a, b = _picture(auth_client, aid), _picture(auth_client, aid)
    _bin(auth_client, [a["id"], b["id"]])
    with SessionLocal() as other:
        studio_bin.take_out(other, [a["id"]])  # not committed yet
        assert _purge() == 1  # b; it doesn't wait for a
        other.commit()
    assert _purge() == 0
    assert _ids(auth_client) == [a["id"]] and Path(a["result_path"]).exists()
    with SessionLocal() as db:
        assert db.get(Job, b["id"]).status == "deleted"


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
    from app.api.studio import purge_bin
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job
    from app.models import VideoProject, VideoShot
    from app.services.studio_bin import BIN_DAYS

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
    command.upgrade(cfg, "0017")
    with dbmod.engine.begin() as conn:
        assert conn.execute(text("SELECT name, binned_at FROM asset_generation_jobs")).all() == [("", None)]
    command.downgrade(cfg, "0016")
    with dbmod.engine.begin() as conn:
        assert not {"name", "binned_at"} & {c["name"] for c in inspect(conn).get_columns("asset_generation_jobs")}
        assert conn.execute(text("SELECT count(*) FROM asset_generation_jobs")).scalar() == 1


def test_delete_puts_a_starred_or_named_result_in_the_bin_as_it_is(auth_client):
    aid = _avatar(auth_client)
    star, named, a = (_picture(auth_client, aid)["id"] for _ in range(3))
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": True})
    auth_client.patch(f"{JOBS}/{named}", json={"name": "Final"})

    def delete(ids, **more):
        return auth_client.post(f"{JOBS}/bulk-bin", json={"ids": ids, "binned": True, "chosen": True, **more})

    assert delete([star, named, a]).json() == {"changed": [star, named, a], "missing": []}
    assert _ids(auth_client) == []
    assert _purge() == 1  # `a`: the star and the name have no last day
    assert _bin(auth_client, [star, named], binned=False)["changed"] == [star, named]
    assert auth_client.get(f"{JOBS}/{star}").json()["favorite"] is True
    assert auth_client.get(f"{JOBS}/{named}").json()["name"] == "Final"
    # It isn't for "Keep this one", nor for putting back.
    assert delete([star], keep=named).status_code == 422
    assert auth_client.post(f"{JOBS}/bulk-bin", json={"ids": [a], "binned": False, "chosen": True}).status_code == 422


def test_what_is_still_being_made_is_not_put_in_by_delete(auth_client):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job

    with SessionLocal() as db:
        row = Job(owner_kind="none", owner_id=0, prompt="x", status="polling")
        db.add(row)
        db.commit()
        running = row.id
    r = auth_client.post(f"{JOBS}/bulk-bin", json={"ids": [running], "binned": True, "chosen": True})
    assert r.json() == {"changed": [], "missing": [running]}


def test_what_finished_just_before_delete_goes_in_the_bin(auth_client):
    """Delete was asked about something still being made; the server decides
    what it is when it gets there."""
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job

    aid = _avatar(auth_client)
    done = _picture(auth_client, aid)  # finished while the question was open
    star, old = (_picture(auth_client, aid)["id"] for _ in range(2))
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": True})
    _bin(auth_client, [old])
    with SessionLocal() as db:
        rows = [Job(owner_kind="none", owner_id=0, prompt="x", status=s) for s in ("pending", "polling")]
        db.add_all(rows)
        db.commit()
        running = [r.id for r in rows]

    def delete(ids, **more):
        r = auth_client.post(f"{JOBS}/bulk-delete", json={"ids": ids, **more})
        assert r.status_code == 200, r.text
        return r.json()

    assert delete([done["id"], running[0], star, old, 999999, running[1]], unfinished=True) == {
        "deleted": [running[0], old, running[1]], "missing": [999999], "binned": [done["id"], star]}
    assert _ids(auth_client, binned=True) == [star, done["id"]] and Path(done["result_path"]).exists()
    assert _bin(auth_client, [done["id"]], binned=False)["changed"] == [done["id"]]
    # Without it, for good, as asked.
    assert delete([done["id"]]) == {"deleted": [done["id"]], "missing": [], "binned": []}


def test_a_result_that_lands_during_the_delete_is_not_lost(auth_client):
    """The worker commits its result while the delete waits for the row."""
    import threading

    from app.db import SessionLocal, engine
    from app.models import AssetGenerationJob as Job

    if engine.dialect.name != "postgresql":
        pytest.skip("rows are only locked by PostgreSQL")
    with SessionLocal() as db:
        row = Job(owner_kind="none", owner_id=0, prompt="x", status="polling")
        db.add(row)
        db.commit()
        jid = row.id
    said = []
    with SessionLocal() as worker:
        worker.query(Job).filter(Job.id == jid).update({"status": "completed"})
        t = threading.Thread(target=lambda: said.append(
            auth_client.post(f"{JOBS}/bulk-delete", json={"ids": [jid], "unfinished": True}).json()))
        t.start()
        t.join(1)
        assert t.is_alive()  # it waits
        worker.commit()
    t.join(20)
    assert said == [{"deleted": [], "missing": [], "binned": [jid]}]


def _empty(client, until=None) -> dict:
    r = client.post("/api/studio/bin/empty", params={"until": until or client.get("/api/studio/bin").json()["until"]})
    assert r.status_code == 200, r.text
    return r.json()


def test_emptying_the_bin_by_hand(auth_client, monkeypatch):
    from app.api import studio
    from app.db import SessionLocal
    from app.models import VideoProject, VideoShot

    aid = _avatar(auth_client)
    pictures = [_picture(auth_client, aid) for _ in range(6)]
    star, used, out, *plain = (p["id"] for p in pictures)
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": True})
    r = auth_client.post(f"{JOBS}/bulk-bin", json={"ids": [star, used, *plain], "binned": True, "chosen": True})
    assert len(r.json()["changed"]) == 5
    with SessionLocal() as db:
        db.add(VideoProject(id=900, title="Film"))
        db.add(VideoShot(project_id=900, prompt="a lake", first_frame_job_id=used))
        db.commit()
    monkeypatch.setattr(studio, "_PURGE_BATCH", 2)
    monkeypatch.setattr(studio, "_PURGE_MOST", 2)

    def empty() -> dict:
        return _empty(auth_client)

    assert empty() == {"deleted": 2, "in_use": 1, "more": True}
    assert empty()["deleted"] == 2
    assert empty() == {"deleted": 0, "in_use": 1, "more": False}
    assert _ids(auth_client, binned=True) == [used] and _ids(auth_client) == [out]
    assert [Path(p["result_path"]).exists() for p in pictures] == [False, True, True, False, False, False]


def test_emptying_the_bin_leaves_what_goes_in_meanwhile(auth_client):
    aid = _avatar(auth_client)
    a, b = (_picture(auth_client, aid)["id"] for _ in range(2))
    _bin(auth_client, [a, b])
    _set_binned([b], datetime.utcnow() + timedelta(minutes=5))
    assert _empty(auth_client)["deleted"] == 1
    assert _ids(auth_client, binned=True) == [b]


def test_a_big_bin_is_emptied_up_to_when_it_was_asked(auth_client, monkeypatch):
    from app.api import studio

    monkeypatch.setattr(studio, "_PURGE_BATCH", 1)
    monkeypatch.setattr(studio, "_PURGE_MOST", 1)
    aid = _avatar(auth_client)
    a, b, late = (_picture(auth_client, aid)["id"] for _ in range(3))
    _bin(auth_client, [a, b])
    now = auth_client.get("/api/studio/bin").json()
    assert (now["count"], now["in_use"], now["picked"]) == (2, 0, 0)
    _bin(auth_client, [late])  # Delete on another device, while the question is open
    assert _empty(auth_client, now["until"]) == {"deleted": 1, "in_use": 0, "more": True}
    assert _empty(auth_client, now["until"])["deleted"] == 1
    assert _empty(auth_client, now["until"] + "Z")["deleted"] == 0
    assert _ids(auth_client, binned=True) == [late]
    # A time to come doesn't reach further than now, and there is always one.
    _set_binned([late], datetime.utcnow() + timedelta(minutes=5))
    assert _empty(auth_client, "2999-01-01T00:00:00")["deleted"] == 0
    assert auth_client.post("/api/studio/bin/empty").status_code == 422


def test_what_the_question_about_the_bin_says(auth_client):
    from app.db import SessionLocal
    from app.models import VideoProject, VideoShot

    aid = _avatar(auth_client)
    star, named, used, plain, _out = (_picture(auth_client, aid)["id"] for _ in range(5))
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": True})
    auth_client.patch(f"{JOBS}/{named}", json={"name": "Final"})
    auth_client.patch(f"{JOBS}/{used}", json={"name": "First frame"})
    auth_client.post(f"{JOBS}/bulk-bin", json={"ids": [star, named, used, plain], "binned": True, "chosen": True})
    with SessionLocal() as db:
        db.add(VideoProject(id=900, title="Film"))
        db.add(VideoShot(project_id=900, prompt="a lake", first_frame_job_id=used))
        db.commit()
    now = auth_client.get("/api/studio/bin").json()
    assert (now["count"], now["in_use"], now["picked"]) == (4, 1, 2)  # the used one stays, name or not
    assert _empty(auth_client, now["until"]) == {"deleted": 3, "in_use": 1, "more": False}


def test_the_days_run_from_when_the_star_or_name_came_off(auth_client):
    aid = _avatar(auth_client)
    star, named = (_picture(auth_client, aid)["id"] for _ in range(2))
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": True})
    auth_client.patch(f"{JOBS}/{named}", json={"name": "Final"})
    auth_client.post(f"{JOBS}/bulk-bin", json={"ids": [star, named], "binned": True, "chosen": True})
    assert _purge(40) == 0
    auth_client.patch(f"{JOBS}/{star}", json={"favorite": False})
    auth_client.patch(f"{JOBS}/{named}", json={"name": ""})
    assert _purge(41) == _purge(69) == 0  # not the night after
    assert _purge(71) == 2


def test_emptying_the_bin_needs_a_sign_in(client):
    assert client.get("/api/studio/bin").status_code == 401
    assert client.post("/api/studio/bin/empty", params={"until": "2026-01-01T00:00:00"}).status_code == 401
