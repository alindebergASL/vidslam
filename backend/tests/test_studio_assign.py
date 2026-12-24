"""Who a Studio result is kept with: a label that can change at any time,
apart from who it was made under, which the content filter reads. Also the
clean-up of results that were filed under someone nobody had picked."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from .test_clip_cast_link import FORCED, NEW_PICTURE, _continued, _seen, _uploaded
from .test_frame_to_picture import _animated_from, _clip_row, _frame_of, _source
from .test_studio_folders import _folder, _ids, _made, _move


def _bob(client, name="Bob") -> int:
    return client.post("/api/avatars", json={"name": name}).json()["id"]


def _beach(client) -> int:
    return client.post("/api/ingredients", json={"name": "Beach", "kind": "scene"}).json()["id"]


def _with(client, job_id: int) -> tuple:
    j = client.get(f"/api/studio/jobs/{job_id}").json()
    return j["for_avatar_id"], j["for_ingredient_id"]


def _made_under(client, job_id: int) -> tuple:
    j = client.get(f"/api/studio/jobs/{job_id}").json()
    return j["owner_kind"], j["owner_id"]


def _assign(client, ids: list[int], kind: str, owner: int = 0) -> dict:
    r = client.post("/api/studio/jobs/bulk-assign", json={"ids": ids, "for_kind": kind, "for_id": owner})
    assert r.status_code == 200, r.text
    return r.json()


def _set(**values) -> None:
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.query(models.AssetGenerationJob).update(values)
        db.commit()


def test_assigning_is_a_label_and_can_be_undone(auth_client, tmp_path):
    from app import models
    from app.db import SessionLocal

    bob, beach = _bob(auth_client), _beach(auth_client)
    picture, his = _made(auth_client), _made(auth_client, owner_kind="avatar", owner_id=bob)
    clip = _clip_row(tmp_path, 0, owner_kind="none")
    gone = _made(auth_client)
    auth_client.delete(f"/api/studio/jobs/{gone}")
    assert [_with(auth_client, i) for i in (picture, his, clip)] == [(None, None), (bob, None), (None, None)]
    then = datetime(2026, 1, 2, 3, 4, 5)
    _set(updated_at=then)
    out = _assign(auth_client, [picture, his, clip, gone, 999], "ingredient", beach)
    assert out == {"assigned": [{"id": picture, "from_kind": "none", "from_id": 0},
                                {"id": his, "from_kind": "avatar", "from_id": bob},
                                {"id": clip, "from_kind": "none", "from_id": 0}], "missing": [gone, 999]}
    assert {_with(auth_client, i) for i in (picture, his, clip)} == {(None, beach)}
    for a in out["assigned"]:
        _assign(auth_client, [a["id"]], a["from_kind"], a["from_id"])
    assert [_with(auth_client, i) for i in (picture, his, clip)] == [(None, None), (bob, None), (None, None)]
    # Nothing was added to Cast, and who each was made under never moved.
    assert auth_client.get(f"/api/ingredients/{beach}").json()["assets"] == []
    assert [_made_under(auth_client, i) for i in (picture, his)] == [("none", 0), ("avatar", bob)]
    with SessionLocal() as db:
        assert {db.get(models.AssetGenerationJob, i).updated_at for i in (picture, his, clip)} == {then}


@pytest.mark.parametrize("who", [("avatar", 99), ("ingredient", 99), ("none", 5)])
def test_assigning_to_someone_who_is_gone_is_refused(auth_client, who):
    a = _made(auth_client)
    r = auth_client.post("/api/studio/jobs/bulk-assign", json={"ids": [a], "for_kind": who[0], "for_id": who[1]})
    assert r.status_code == 404
    # Left out, it would take everyone off by accident.
    assert auth_client.post("/api/studio/jobs/bulk-assign", json={"ids": [a]}).status_code == 422


def test_listing_by_who_it_is_kept_with(auth_client):
    bob, anna, beach = _bob(auth_client), _bob(auth_client, "Anna"), _beach(auth_client)
    a, b, c, d = (_made(auth_client) for _ in range(4))
    _assign(auth_client, [a], "avatar", bob)
    _assign(auth_client, [b], "ingredient", beach)
    box = _folder(auth_client, "Box")
    _move(auth_client, [c], box)
    assert _ids(auth_client, for_kind="avatar", for_id=bob) == [a]
    assert _ids(auth_client, for_kind="ingredient", for_id=beach) == [b]
    assert _ids(auth_client, for_kind="none") == [d, c]
    assert _ids(auth_client, unsorted=True) == [d]
    assert auth_client.get("/api/studio/folders").json()["unsorted"] == 1
    # A picture saved to Anna's Cast shows under her too, and under nobody no more.
    for job in (a, d):
        r = auth_client.post(f"/api/studio/jobs/{job}/save", json={"owner_kind": "avatar", "owner_id": anna})
        assert r.status_code == 200, r.text
    assert _ids(auth_client, for_kind="avatar", for_id=anna) == [d, a]
    assert _with(auth_client, a) == (bob, None) and _with(auth_client, d) == (anna, None)
    assert _ids(auth_client, unsorted=True) == []


def test_what_is_made_from_a_result_is_kept_with_the_same_one(auth_client, tmp_path):
    bob, beach = _bob(auth_client), _beach(auth_client)
    picture = _made(auth_client)
    clips = [_clip_row(tmp_path, 0, owner_kind="none") for _ in range(2)]
    _assign(auth_client, [picture, *clips], "avatar", bob)
    again = auth_client.post(f"/api/studio/jobs/{picture}/retry", json={}).json()["id"]
    bigger = auth_client.post(f"/api/studio/jobs/{picture}/upscale", json={"factor": 2}).json()["id"]
    joined = auth_client.post("/api/studio/join-clips", json={"job_ids": clips}).json()["id"]
    _ref, cont = _continued(auth_client, clips[0])
    made = [again, bigger, _frame_of(auth_client, clips[0]), joined, cont["id"], cont["first_frame_job_id"],
            cont["options"]["join_job_id"]]
    assert {i: _with(auth_client, i) for i in made} == dict.fromkeys(made, (bob, None))
    assert {_made_under(auth_client, i) for i in made} == {("none", 0)}
    # A retry follows the result it runs again, not what that was made from.
    _assign(auth_client, [bigger], "ingredient", beach)
    r = auth_client.post(f"/api/studio/jobs/{bigger}/retry", json={})
    assert r.json()["for_ingredient_id"] == beach and _with(auth_client, r.json()["id"]) == (None, beach)


def test_deleting_them_leaves_the_results_with_nobody(auth_client):
    bob, beach = _bob(auth_client), _beach(auth_client)
    a, b = _made(auth_client), _made(auth_client)
    _assign(auth_client, [a], "avatar", bob)
    _assign(auth_client, [b], "ingredient", beach)
    assert auth_client.delete(f"/api/avatars/{bob}").status_code == 204
    assert auth_client.delete(f"/api/ingredients/{beach}").status_code == 204
    assert _with(auth_client, a) == _with(auth_client, b) == (None, None)


def test_the_label_never_changes_the_content_filter(auth_client, tmp_path):
    """An upload keeps the filter whoever it is kept with, a new picture
    stays one, and a character's stays theirs once taken off them."""
    bob, beach = _bob(auth_client), _beach(auth_client)
    nobodys = _frame_of(auth_client, _uploaded(auth_client, tmp_path, 0, "none")["id"])
    his = _frame_of(auth_client, _uploaded(auth_client, tmp_path, bob)["id"])
    new = _made(auth_client)
    before = [_source(i) for i in (nobodys, his, new)]
    for who in (("ingredient", beach), ("avatar", bob), ("none", 0)):
        _assign(auth_client, [nobodys, his, new], *who)
        assert [_source(i) for i in (nobodys, his, new)] == before
        for made_for, kind in ((0, "none"), (beach, "ingredient")):
            assert _seen(_animated_from(auth_client, nobodys, made_for, kind)) == FORCED
            assert _seen(_animated_from(auth_client, his, made_for, kind)) == FORCED
            assert _seen(_animated_from(auth_client, new, made_for, kind)) == NEW_PICTURE


def test_finding_results_nobody_picked_anyone_for(auth_client, tmp_path):
    """Plain generations from before that could be left open, and what was
    made from only those. Not: one with a Cast picture, an upload, one saved
    to them since, one moved to someone else, or one made since."""
    from app.services.studio_guesses import PICKED_SINCE

    bob, anna = _bob(auth_client), _bob(auth_client, "Anna")
    under = {"owner_kind": "avatar", "owner_id": bob}
    plain, saved, moved = (_made(auth_client, **under) for _ in range(3))
    r = auth_client.post(f"/api/studio/jobs/{saved}/save", json={"asset_type": "lifestyle"})
    pic = r.json()["id"]
    _assign(auth_client, [moved], "avatar", anna)
    with_picture = _made(auth_client, reference_asset_ids=[pic], **under)
    upload = _uploaded(auth_client, tmp_path, bob)["id"]
    clip = _made(auth_client, "clip", first_frame_job_id=plain, **under)
    of_picture = _made(auth_client, "clip", first_frame_job_id=with_picture, **under)
    bigger = auth_client.post(f"/api/studio/jobs/{plain}/upscale", json={"factor": 2}).json()["id"]
    nobodys = _made(auth_client)
    _set(created_at=PICKED_SINCE - timedelta(days=3))
    # Made since, from a guessed one: it was filed with it.
    late = auth_client.post(f"/api/studio/jobs/{plain}/upscale", json={"factor": 2}).json()["id"]
    picked = _made(auth_client, **under)

    def found() -> list[int]:
        return auth_client.get("/api/studio/guessed").json()["ids"]

    assert found() == [late, bigger, clip, plain]
    assert not {saved, moved, with_picture, upload, of_picture, nobodys, picked} & set(found())
    out = _assign(auth_client, found(), "none")
    assert found() == []
    assert set(_ids(auth_client, unsorted=True)) == {late, bigger, clip, plain, nobodys}
    # Undo, exactly.
    _assign(auth_client, [a["id"] for a in out["assigned"]], "avatar", bob)
    assert found() == [late, bigger, clip, plain]


def test_migration_0014_starts_everyone_where_they_were(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import inspect, text

    from app import config
    from app import db as dbmod

    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    dbmod.reset_engine(url)
    command.upgrade(dbmod._alembic_config(), "head")
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.add_all([models.Avatar(id=1, name="Bob"), models.Ingredient(id=1, name="Beach", kind="scene")])
        db.flush()
        owners = [("avatar", 1), ("avatar", 77), ("ingredient", 1), ("none", 0), ("none", 0)]
        jobs = [models.AssetGenerationJob(owner_kind=k, owner_id=i, status="completed") for k, i in owners]
        db.add_all(jobs)
        db.flush()
        db.add(models.Asset(owner_kind="ingredient", ingredient_id=1, asset_type="reference", file_path="x",
                            generation_job_id=jobs[4].id))
        db.commit()
    command.downgrade(dbmod._alembic_config(), "0013")
    assert "for_avatar_id" not in {c["name"] for c in inspect(dbmod.engine).get_columns("asset_generation_jobs")}
    command.upgrade(dbmod._alembic_config(), "head")
    with dbmod.engine.connect() as conn:
        rows = conn.execute(text("SELECT owner_kind, owner_id, for_avatar_id, for_ingredient_id "
                                 "FROM asset_generation_jobs ORDER BY id")).all()
        assert [tuple(r) for r in rows] == [("avatar", 1, 1, None), ("avatar", 77, None, None),
                                            ("ingredient", 1, None, 1), ("none", 0, None, None),
                                            ("none", 0, None, 1)]
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
